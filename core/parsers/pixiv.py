import asyncio
import html as html_module
import re
import zipfile
from collections.abc import Awaitable
from datetime import datetime
from pathlib import Path
from re import Match
from typing import Any, ClassVar

import httpx
from PIL import Image

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader
from ..exception import ParseException
from ..models import (
    Author,
    Content,
    FileContent,
    ImageContent,
    MediaSource,
    ParseResult,
    Platform,
    SendGroup,
    TextContent,
)
from ..utils.cookie import CookieJar
from ..utils.translate import TranslateMixin
from .base import BaseParser, handle

PIXIV_BASE = "https://www.pixiv.net"
PIXIV_IMG_HEADERS: dict[str, str] = {
    "Referer": f"{PIXIV_BASE}/",
    "User-Agent": COMMON_HEADER["User-Agent"],
}


class PixivAPI:
    """Pixiv api"""

    def __init__(
        self,
        cookiejar: CookieJar,
        proxy: str | None,
        timeout: float,
    ) -> None:
        self._proxy = proxy
        self._timeout = timeout
        self._headers: dict[str, str] = {
            "Referer": f"{PIXIV_BASE}/",
            "User-Agent": COMMON_HEADER["User-Agent"],
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if cookiejar.cookies_str:
            self._headers["Cookie"] = cookiejar.cookies_str
        self._client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                proxy=self._proxy,
                follow_redirects=True,
                timeout=self._timeout,
                headers=self._headers,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get(self, path: str) -> Any:
        url = f"{PIXIV_BASE}{path}"
        try:
            resp = await self.client.get(url)
        except httpx.HTTPError as e:
            raise ParseException(f"Pixiv API 请求失败: {e}") from e
        if resp.status_code != 200:
            raise ParseException(f"Pixiv API 返回 HTTP {resp.status_code}")
        data = resp.json()
        if data.get("error"):
            msg = data.get("message", "未知错误")
            raise ParseException(f"Pixiv API 错误: {msg}")
        return data["body"]

    async def get_raw(self, url: str) -> httpx.Response:
        """直接 GET（用于获取 HTML 页面）"""
        return await self.client.get(url)

    # ---- 作品 ----

    async def get_illust_detail(self, pid: str) -> dict[str, Any]:
        return await self._get(f"/ajax/illust/{pid}")  # type: ignore[return-value]

    async def get_pages(self, pid: str) -> list[dict[str, Any]]:
        return await self._get(f"/ajax/illust/{pid}/pages")  # type: ignore[return-value]

    async def get_ugoira_meta(self, pid: str) -> dict[str, Any]:
        return await self._get(f"/ajax/illust/{pid}/ugoira_meta")  # type: ignore[return-value]

    async def get_ugoira_meta_safe(self, pid: str) -> dict[str, Any] | None:
        """获取动图元数据，404 或其他错误时返回 None（调用方可回退为普通插画）"""
        url = f"{PIXIV_BASE}/ajax/illust/{pid}/ugoira_meta"
        try:
            resp = await self.client.get(url)
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        data = resp.json()
        if data.get("error"):
            return None
        return data["body"]  # type: ignore[return-value]

    # ---- 用户 ----

    async def get_user_detail(self, uid: str) -> dict[str, Any]:
        return await self._get(f"/ajax/user/{uid}")  # type: ignore[return-value]

    # ---- 小说 ----

    async def get_novel_detail(self, nid: str) -> dict[str, Any]:
        return await self._get(f"/ajax/novel/{nid}")  # type: ignore[return-value]

    # ---- 系列 ----

    async def get_novel_series_total(self, series_id: str) -> int | None:
        """小说系列总话数：/ajax/novel/series/{id} → body.total"""
        try:
            body = await self._get(f"/ajax/novel/series/{series_id}")
            if isinstance(body, dict):
                total = body.get("total")
                if total is not None:
                    return int(total)
        except ParseException:
            pass
        return None

    async def get_manga_series_total(self, series_id: str, user_id: str) -> int | None:
        """取漫画系列总话数"""
        url = f"{PIXIV_BASE}/user/{user_id}/series/{series_id}"
        try:
            resp = await self.client.get(url)
            if resp.status_code != 200:
                return None
            match = re.search(r"(\d+)部作品", resp.text)
            if match:
                return int(match.group(1))
        except httpx.HTTPError:
            pass
        return None


class PixivHelper:
    """utils"""

    # ---- 文本格式化 ----

    @staticmethod
    def clean_html(text: str) -> str:
        text = re.sub(r"<[^>]+>", "", text)
        return html_module.unescape(text).strip()

    @staticmethod
    def format_tags(tags_data: dict[str, Any]) -> str:
        """格式化标签：#原文(翻译) 或 #原文"""
        tags = tags_data.get("tags", [])
        parts: list[str] = []
        for tag_info in tags:
            tag = tag_info.get("tag", "")
            if not tag:
                continue
            translation_obj = tag_info.get("translation")
            if isinstance(translation_obj, dict):
                translation = translation_obj.get("en", "")
            else:
                translation = translation_obj or ""
            if translation:
                parts.append(f"#{tag}({translation})")
            else:
                parts.append(f"#{tag}")
        return ", ".join(parts)

    @staticmethod
    def build_text(body: dict[str, Any]) -> str:
        description = PixivHelper.clean_html(body.get("description", ""))
        tags_text = PixivHelper.format_tags(body.get("tags", {}))
        parts: list[str] = []
        if description:
            parts.append(f"简介: {description}")
        if tags_text:
            parts.append(f"标签: {tags_text}")
        return "\n".join(parts)

    @staticmethod
    def clean_novel_text(text: str) -> str:
        text = text.replace("[newpage]", "\n\n---\n\n")
        text = re.sub(r"\[\[jumpuri:\s*([^>]+?)\s*>[^\]]*\]\]", r"\1", text)
        text = re.sub(r"\[\[rb:\s*([^>]+?)\s*>[^\]]*\]\]", r"\1", text)
        text = re.sub(r"\[\[jump:[^\]]*\]\]", "", text)
        return text

    @staticmethod
    def parse_timestamp(date_str: str) -> int | None:
        if not date_str:
            return None
        try:
            dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
            return int(dt.timestamp())
        except (ValueError, TypeError):
            return None

    # ---- 文件构建 ----

    @staticmethod
    def imgs_to_pdf(img_paths: list[Path], save_path: Path) -> Path:
        if not img_paths:
            raise ParseException("图片列表为空")
        images: list[Image.Image] = []
        for img_path in img_paths:
            with Image.open(img_path) as img:
                images.append(img.convert("RGB"))
        images[0].save(
            save_path,
            "PDF",
            save_all=True,
            append_images=images[1:],
        )
        return save_path

    @staticmethod
    def build_gif_sync(
        zip_path: Path, frames: list[dict[str, Any]], gif_path: Path
    ) -> None:
        images: list[Image.Image] = []
        durations: list[int] = []
        with zipfile.ZipFile(zip_path) as zf:
            for frame in frames:
                file_name = frame.get("file", "")
                delay = frame.get("delay", 100)
                if not file_name:
                    continue
                with zf.open(file_name) as f:
                    img = Image.open(f)
                    img.load()
                    images.append(img)
                    durations.append(delay)
        if not images:
            raise ParseException("动图帧提取失败")
        images[0].save(
            gif_path,
            "GIF",
            save_all=True,
            append_images=images[1:],
            duration=durations,
            loop=0,
        )


class PixivParser(TranslateMixin, BaseParser):
    """Pixiv 解析器"""

    platform: ClassVar[Platform] = Platform(name="pixiv", display_name="Pixiv")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.downloader = AiohttpDownloader(
            config, headers=PIXIV_IMG_HEADERS, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.mycfg = config.parser.pixiv
        self.cookiejar = CookieJar(config, self.mycfg, domain="pixiv.net")
        self.api = PixivAPI(
            cookiejar=self.cookiejar,
            proxy=self.proxy,
            timeout=self.cfg.network.common_timeout,
        )

        self._resources.push_async_callback(self.api.close)

    async def _build_pdf(self, img_paths_task: Awaitable[list[Path]], pid: str) -> Path:
        paths = await img_paths_task
        if not paths:
            raise ParseException("漫画图片下载失败")
        pdf_path = self.cfg.temp_dir / f"pixiv_{pid}.pdf"
        await asyncio.to_thread(PixivHelper.imgs_to_pdf, paths, pdf_path)
        return pdf_path

    async def _build_gif(self, pid: str, meta_body: dict[str, Any]) -> Path:
        zip_url = meta_body.get("originalSrc") or meta_body.get("src", "")
        if not zip_url:
            raise ParseException("动图元数据缺少 zip 地址")
        frames = meta_body.get("frames", [])
        if not frames:
            raise ParseException("动图帧数据为空")

        zip_path = await self.downloader.download_file(
            zip_url, file_name=f"ugoira_{pid}.zip"
        )
        gif_path = self.cfg.temp_dir / f"pixiv_{pid}.gif"
        await asyncio.to_thread(PixivHelper.build_gif_sync, zip_path, frames, gif_path)
        return gif_path

    def _nsfw_action(self, x_restrict: Any) -> str | None:
        """Block Pixiv R18 and R18G works unless ``allow_r18`` is enabled.

        Args:
            x_restrict: Pixiv's content restriction level. Missing or invalid
                values are treated as restricted.

        Returns:
            ``"ignore"`` for blocked restricted content, otherwise ``None``.
        """
        if getattr(self.mycfg, "allow_r18", False) is True:
            return None
        try:
            restriction_level = int(x_restrict)
        except (TypeError, ValueError):
            return "ignore"
        return None if restriction_level == 0 else "ignore"

    @staticmethod
    def _truncate_card_text(text: str, limit: int) -> tuple[str, str]:
        """按上限截断卡片正文，返回 (显示文本, 溢出文本)。

        Args:
            text: 完整卡片正文。
            limit: 字数上限；0 表示不限制。

        Returns:
            截断后用于卡片的文本，以及需要另行发送的剩余部分。
        """
        limit = limit if limit is not None and limit >= 0 else 2000
        if not limit or len(text) <= limit:
            return text, ""
        # 优先截在换行或句末，避免把一个词切开
        end = max(
            text.rfind("\n", 0, limit + 1),
            text.rfind("。", 0, limit + 1),
            text.rfind("！", 0, limit + 1),
            text.rfind("？", 0, limit + 1),
        )
        if end < limit // 2:
            end = limit
        return text[:end].rstrip(), text[end:].lstrip()

    @staticmethod
    def _split_long_text(text: str, size: int = 1200) -> list[str]:
        """把长文切成多段，优先在换行处断开，供合并转发使用。"""
        chunks: list[str] = []
        while len(text) > size:
            end = text.rfind("\n", 0, size + 1)
            if end < size // 2:
                end = size
            piece = text[:end].strip()
            if piece:
                chunks.append(piece)
            text = text[end:].strip()
        if text:
            chunks.append(text)
        return chunks

    async def _build_card_text(self, body: dict[str, Any], title: str) -> str:
        """组装卡片正文：简介按推特的方式翻译，标签保留原文。

        标签不参与翻译：模型容易把 ``#原神(ゲンシン)`` 一起译掉，
        失去原文检索意义；渲染器会把 ``#标签`` 单独标蓝。

        Returns:
            卡片正文；无简介无标签时返回空串。
        """
        description = PixivHelper.clean_html(body.get("description", ""))
        tags_text = PixivHelper.format_tags(body.get("tags", {}))

        translated = None
        if description or title:
            source = "\n".join(part for part in (title, description) if part)
            translated = await self._translate(source)

        parts: list[str] = []
        if translated:
            body_text, _lang, label = translated
            parts.append(f"【{label}】\n{body_text}")
        elif description:
            parts.append(f"简介: {description}")
        if tags_text:
            parts.append(f"标签: {tags_text}")

        text = "\n\n".join(parts)
        if translated and description:
            text += f"\n\n────────────────────\n\n【原文】\n{description}"
        return text

    async def _get_author(self, uid: str) -> Author:
        """获取作者信息"""
        body = await self.api.get_user_detail(uid)
        name = body.get("name", "未知作者")
        avatar_url = body.get("imageBig") or body.get("image")
        return Author(
            name,
            avatar=self.downloader.download_img(avatar_url) if avatar_url else None,
        )

    def _cover_contents(self, cover_url: str) -> list[Content]:
        """Describe a cover image for unrestricted Pixiv content.

        Args:
            cover_url: URL of the cover image.

        Returns:
            Cover content, or an empty list when unavailable.
        """
        if not cover_url:
            return []
        return [ImageContent(self.downloader.download_img(cover_url))]

    async def _get_series_info(self, body: dict[str, Any], user_id: str) -> str:
        """从 seriesNavData 提取系列进度信息"""
        series_nav = body.get("seriesNavData")
        if not series_nav or not isinstance(series_nav, dict):
            return ""

        series_id = series_nav.get("seriesId", "")
        order = series_nav.get("order", 0)
        series_title = series_nav.get("title", "")
        series_type = series_nav.get("seriesType", "manga")
        series_url = (
            f"{PIXIV_BASE}/user/{user_id}/series/{series_id}"
            if series_id and user_id
            else ""
        )
        series_label = "小说系列" if series_type == "novel" else "漫画系列"

        total: int | None = None
        if series_id:
            if series_type == "novel":
                total = await self.api.get_novel_series_total(series_id)
            else:
                total = await self.api.get_manga_series_total(series_id, user_id)

        if total is not None:
            return (
                f"总共 {total} 话，现在下载第 {order} 话\n{series_label}: {series_url}"
            )
        return (
            f"系列: {series_title}\n当前下载第 {order} 话\n{series_label}: {series_url}"
        )

    @handle("pixiv.net/artworks", r"pixiv\.net/artworks/(?P<pid>\d+)")
    # 本地化页面：pixiv.net/en/artworks/123、/zh/artworks/123
    @handle("pixiv.net", r"pixiv\.net/[a-z]{2}/artworks/(?P<pid>\d+)")
    async def _handle_artworks(self, searched: Match[str]) -> ParseResult:
        pid = searched.group("pid")
        body = await self.api.get_illust_detail(pid)
        illust_type = int(body.get("illustType", 0))
        if illust_type == 1:
            return await self._handle_manga(pid, body)
        return await self._handle_illust(pid, body)

    @handle("pid", r"(?<![a-zA-Z])pid\s*(?P<pid>\d+)")
    @handle("pixivid", r"(?<![a-zA-Z])pixivid\s*(?P<pid>\d+)")
    async def _handle_pid(self, searched: Match[str]) -> ParseResult:
        pid = searched.group("pid")
        # 先尝试插画/漫画 API
        try:
            body = await self.api.get_illust_detail(pid)
        except ParseException:
            body = None
        if body is not None:
            illust_type = int(body.get("illustType", 0))
            if illust_type == 1:
                return await self._handle_manga(pid, body)
            return await self._handle_illust(pid, body)
        # 再尝试小说 API
        try:
            body = await self.api.get_novel_detail(pid)
        except ParseException:
            raise ParseException(f"PID {pid} 不是有效的插画/漫画/小说 ID")
        return await self._handle_novel_core(pid, body)

    @handle("pixiv.net/novel/show", r"pixiv\.net/novel/show\.php\?id=(?P<nid>\d+)")
    @handle("pixiv.net/novel/", r"pixiv\.net/novel/(?P<nid>\d+)")
    async def _handle_novel(self, searched: Match[str]) -> ParseResult:
        nid = searched.group("nid")
        body = await self.api.get_novel_detail(nid)
        return await self._handle_novel_core(nid, body)

    async def _handle_novel_core(self, nid: str, body: dict[str, Any]) -> ParseResult:
        if self._nsfw_action(body.get("xRestrict")) == "ignore":
            return self.result(extra={"info": "R18/R18G 内容已忽略"})

        user_id = body.get("userId", "")
        author = await self._get_author(user_id)

        title = body.get("title") or ""
        description = PixivHelper.clean_html(body.get("description", ""))
        tags_text = PixivHelper.format_tags(body.get("tags", {}))
        tags_line = f"标签: {tags_text}" if tags_text else ""
        character_count = int(body.get("characterCount", 0))

        # 封面
        cover_contents = self._cover_contents(body.get("coverUrl", ""))

        # 小说正文：直接从 API 的 content 字段获取
        novel_text = body.get("content", "")
        if not novel_text:
            raise ParseException("小说正文为空")
        novel_text = PixivHelper.clean_novel_text(novel_text)
        txt_path = self.cfg.temp_dir / f"pixiv_{nid}.txt"
        await asyncio.to_thread(
            lambda: txt_path.write_text(novel_text, encoding="utf-8")
        )

        # 简介的原文与译文分开成两张卡：长简介各自截断，溢出部分走合并转发。
        # 标签不参与翻译，两张卡都保留原文（渲染时标蓝）。
        original_text = "\n\n".join(
            part
            for part in (
                f"简介: {description}" if description else "",
                tags_line,
            )
            if part
        )
        translated = await self._translate(description) if description else None
        translated_text = ""
        if translated:
            body_text, _lang, label = translated
            translated_text = "\n\n".join(
                part
                for part in (f"【{label}】\n{body_text}", tags_line)
                if part
            )

        limit = self.cfg.send.card_text_limit
        if limit is None:
            limit = 2000
        url = f"{PIXIV_BASE}/novel/show.php?id={nid}"
        send_groups: list[SendGroup] = []
        overflow: list[str] = []

        if translated:
            original_show, original_rest = self._truncate_card_text(
                original_text, limit
            )
            translated_show, translated_rest = self._truncate_card_text(
                translated_text, limit
            )
            for card_title, card_text in (
                (f"[原文] {title}", original_show),
                (f"[译文] {title}", translated_show),
            ):
                send_groups.append(
                    SendGroup(
                        contents=[],
                        render_card=True,
                        card=self.result(
                            author=author,
                            title=card_title,
                            text=card_text,
                            url=url,
                            contents=cover_contents,
                        ),
                    )
                )
            if original_rest:
                overflow.append(f"【原文·续】\n{original_rest}")
            if translated_rest:
                overflow.append(f"【译文·续】\n{translated_rest}")
        else:
            original_show, original_rest = self._truncate_card_text(
                original_text, limit
            )
            send_groups.append(
                SendGroup(
                    contents=[],
                    render_card=True,
                    card=self.result(
                        author=author,
                        title=title,
                        text=original_show,
                        url=url,
                        contents=cover_contents,
                    ),
                )
            )
            if original_rest:
                overflow.append(f"【简介·续】\n{original_rest}")

        if overflow:
            shards = [
                TextContent(piece)
                for chunk in overflow
                for piece in self._split_long_text(chunk)
            ]
            send_groups.append(SendGroup(contents=shards, forward=True))

        send_groups.append(
            SendGroup(
                contents=[
                    FileContent(
                        MediaSource.from_path(txt_path),
                        name=txt_path.name,
                        size=txt_path.stat().st_size,
                    )
                ]
            )
        )

        extra: dict[str, Any] = {}
        if character_count > 0:
            extra["info"] = f"字数: {character_count}"

        return self.result(
            author=author,
            title=title,
            text=translated_text or original_text,
            url=url,
            contents=cover_contents,
            send_groups=send_groups,
            extra=extra,
        )

    async def _handle_illust(self, pid: str, body: dict[str, Any]) -> ParseResult:
        if self._nsfw_action(body.get("xRestrict")) == "ignore":
            return self.result(extra={"info": "R18/R18G 内容已忽略"})

        user_id = body.get("userId", "")
        author = await self._get_author(user_id)

        title = body.get("title") or ""
        text = await self._build_card_text(body, title)
        page_count = int(body.get("pageCount", 1))
        illust_type = int(body.get("illustType", 0))
        cover_url = body.get("urls", {}).get("regular", "")
        create_date = body.get("createDate", "")

        cover_contents = self._cover_contents(cover_url)

        # 动图：尝试获取 ugoira meta，失败时回退为普通插画
        ugoira_meta: dict[str, Any] | None = None
        if illust_type == 2:
            ugoira_meta = await self.api.get_ugoira_meta_safe(pid)
            if ugoira_meta is None:
                illust_type = 0  # 回退为普通插画处理

        send_groups: list[SendGroup] = []

        content_contents: list[Content] = []
        if illust_type == 2 and ugoira_meta is not None:
            content_contents.append(
                ImageContent(
                    MediaSource(lambda: self._build_gif(pid, ugoira_meta)),
                    format="gif",
                )
            )
        else:
            pages = await self.api.get_pages(pid)
            for page in pages:
                url = page.get("urls", {}).get("original")
                if not url:
                    continue
                width, height = page.get("width"), page.get("height")
                dimensions = (
                    (width, height)
                    if isinstance(width, int)
                    and isinstance(height, int)
                    and min(width, height) > 0
                    else None
                )
                content_contents.append(
                    ImageContent(
                        self.downloader.download_img(url),
                        dimensions=dimensions,
                    )
                )
            if not content_contents:
                raise ParseException("未找到插画图片")
        send_groups.append(SendGroup(contents=content_contents))

        extra: dict[str, Any] = {}
        if page_count > 1:
            extra["info"] = f"共 {page_count} 张"
        if ugoira_meta is None and int(body.get("illustType", 0)) == 2:
            fallback_msg = "动图元数据获取失败，已回退为静态图片"
            extra["info"] = (
                f"{extra['info']}\n{fallback_msg}"
                if extra.get("info")
                else fallback_msg
            )

        return self.result(
            author=author,
            title=title,
            text=text,
            url=f"{PIXIV_BASE}/artworks/{pid}",
            contents=cover_contents,
            send_groups=send_groups,
            timestamp=PixivHelper.parse_timestamp(create_date),
            extra=extra,
        )

    async def _handle_manga(self, pid: str, body: dict[str, Any]) -> ParseResult:
        if self._nsfw_action(body.get("xRestrict")) == "ignore":
            return self.result(extra={"info": "R18/R18G 内容已忽略"})

        user_id = body.get("userId", "")
        author = await self._get_author(user_id)

        title = body.get("title") or ""
        text = await self._build_card_text(body, title)
        page_count = int(body.get("pageCount", 1))
        cover_url = body.get("urls", {}).get("regular", "")
        create_date = body.get("createDate", "")

        # 系列信息
        extra_info = await self._get_series_info(body, user_id)

        # max_page 限制
        max_page = self.mycfg.max_page or 0
        if max_page > 0 and page_count > max_page:
            cover_contents = self._cover_contents(cover_url)
            max_page_msg = (
                f"漫画共 {page_count} 页，超过最大页数 {max_page}，跳过下载。"
            )
            extra: dict[str, Any] = {}
            if extra_info:
                extra["info"] = f"{extra_info}\n{max_page_msg}"
            else:
                extra["info"] = max_page_msg
            return self.result(
                author=author,
                title=title,
                text=text,
                url=f"{PIXIV_BASE}/artworks/{pid}",
                contents=cover_contents,
                send_groups=[
                    SendGroup(contents=cover_contents),
                ],
                timestamp=PixivHelper.parse_timestamp(create_date),
                extra=extra,
            )

        # 封面
        cover_contents = self._cover_contents(cover_url)

        # 下载漫画页并构建 PDF
        pages = await self.api.get_pages(pid)
        img_urls = [p.get("urls", {}).get("original", "") for p in pages]
        img_urls = [u for u in img_urls if u]
        if not img_urls:
            raise ParseException("未找到漫画图片")

        pdf_source = MediaSource(
            lambda: self._build_pdf(
                self.downloader.download_imgs_without_raise(img_urls),
                pid,
            )
        )

        send_groups: list[SendGroup] = [
            SendGroup(contents=[FileContent(pdf_source, name=f"pixiv_{pid}.pdf")]),
        ]

        extra: dict[str, Any] = {}
        if extra_info:
            extra["info"] = extra_info

        return self.result(
            author=author,
            title=title,
            text=text,
            url=f"{PIXIV_BASE}/artworks/{pid}",
            contents=cover_contents,
            send_groups=send_groups,
            timestamp=PixivHelper.parse_timestamp(create_date),
            extra=extra,
        )
