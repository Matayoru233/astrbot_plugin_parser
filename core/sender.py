"""Deliver parsed results to chat."""

import asyncio
import re
import shutil
from contextlib import aclosing
from itertools import chain
from pathlib import Path

from astrbot.api import logger
from astrbot.core.message.components import (
    BaseMessageComponent,
    File,
    Image,
    Node,
    Nodes,
    Plain,
    Record,
    Video,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .config import PluginConfig
from .exception import (
    DownloadLimitException,
    DurationLimitException,
    SizeLimitException,
    ZeroSizeException,
)
from .models import (
    AudioContent,
    DynamicContent,
    FileContent,
    GraphicsContent,
    ImageContent,
    MediaSource,
    ParseResult,
    SendGroup,
    TextContent,
    VideoContent,
)
from .service import ParserService
from .utils.transcode import transcode_video_audio_to_lc


class MessageSender:
    """消息发送器。

    发送策略沿用 fork：light/heavy 分类、单重媒体预览卡片、显式分组
    （render_card / force_merge 覆盖）、音频物理改名、卡片已发即算成功。
    媒体下载改用上游 service.load_media 批量惰性加载。
    """

    def __init__(self, config: PluginConfig, service: ParserService):
        self.cfg = config
        self.service = service
        self.renderer = service.renderer

    @staticmethod
    def _safe_filename(name: str) -> str:
        """去掉文件名非法字符，截断时保留扩展名。"""
        cleaned = re.sub(r'[\\/:*?"<>|\r\n]', "_", name).strip().strip(".")
        if not cleaned:
            return "audio.mp3"
        stem, dot, ext = cleaned.rpartition(".")
        if dot and ext and len(ext) <= 5 and ext.isalnum():
            return f"{stem[:120]}{dot}{ext}"
        return cleaned[:120]

    def _to_file_uri(self, path: Path) -> str:
        if not path.is_absolute():
            path = path.resolve()
        return path.as_uri()

    @staticmethod
    def _image_from_path(path: Path) -> Image:
        return Image.fromFileSystem(str(path))

    @staticmethod
    def _video_from_path(path: Path) -> Video:
        return Video.fromFileSystem(str(path))

    @staticmethod
    def _record_from_path(path: Path) -> Record:
        return Record.fromFileSystem(str(path))

    @staticmethod
    def _iter_contents(result: ParseResult):
        return chain(result.contents, result.repost.contents if result.repost else ())

    def _build_send_plan(
        self,
        result: ParseResult,
        contents: list | tuple | None = None,
        *,
        force_merge_override: bool | None = None,
        render_card_override: bool | None = None,
    ) -> dict:
        """只做策略决策，不做 IO。"""
        light, heavy = [], []
        iterable = contents if contents is not None else self._iter_contents(result)
        for cont in iterable:
            match cont:
                case ImageContent() | GraphicsContent() | TextContent():
                    light.append(cont)
                case VideoContent() | AudioContent() | FileContent() | DynamicContent():
                    heavy.append(cont)
                case _:
                    light.append(cont)

        has_explicit_groups = bool(result.send_groups)
        is_single_heavy = len(heavy) == 1 and not light
        # 统一开关 send.render_card 是总闸：关闭时一律不出卡片（上游式）；
        # 打开时按 fork 逻辑——单重媒体且无显式分组才出卡片，显式分组由组标志决定。
        if not self.cfg.send.render_card:
            render_card = False
        else:
            render_card = is_single_heavy and not has_explicit_groups
            if render_card_override is not None:
                render_card = render_card_override

        media_count = len(light) + len(heavy)
        force_merge = (media_count + (1 if render_card else 0)) >= self.cfg.send.forward_threshold
        if force_merge_override is not None:
            force_merge = force_merge_override

        return {
            "light": light,
            "heavy": heavy,
            "render_card": render_card,
            "preview_card": render_card and not force_merge,
            "force_merge": force_merge,
        }

    async def _send_preview_card(
        self,
        event: AstrMessageEvent,
        result: ParseResult,
        plan: dict,
    ) -> bool:
        if not plan["preview_card"]:
            return False
        image_path = await self.renderer.render_card(result)
        if not image_path:
            logger.warning("预览卡片渲染失败，跳过发送")
            return False
        try:
            await event.send(event.chain_result([self._image_from_path(image_path)]))
            return True
        except Exception as exc:
            logger.error(f"预览卡片发送失败: {type(exc).__name__}: {exc!r}")
            return False

    async def _build_segments(
        self,
        result: ParseResult,
        plan: dict,
    ) -> list[BaseMessageComponent]:
        segs: list[BaseMessageComponent] = []

        # 合并转发时卡片内联为一个消息段
        if plan["render_card"] and plan["force_merge"]:
            try:
                if image_path := await self.renderer.render_card(result):
                    segs.append(self._image_from_path(image_path))
            except Exception:
                logger.exception("Failed to prepare parser preview card")

        media = [
            cont
            for cont in plan["light"] + plan["heavy"]
            if isinstance(cont, MediaSource)
        ]
        loaded: dict[MediaSource, object] = {}
        if media:
            async with aclosing(
                self.service.load_media(result, sources=media)
            ) as updates:
                loaded = {update.source: update async for update in updates}

        def outcome(cont):
            update = loaded.get(cont.origin)
            if update is None:
                return None, None
            return update.path, update.error

        # 轻媒体
        for cont in plan["light"]:
            if isinstance(cont, TextContent):
                if cont.text:
                    segs.append(Plain(cont.text))
                continue
            path, error = outcome(cont)
            if path is None or not path.is_file():
                if isinstance(error, (DownloadLimitException, ZeroSizeException)):
                    continue
                if self.cfg.send.show_download_fail_tip:
                    segs.append(Plain("此项媒体下载失败"))
                continue
            if isinstance(cont, ImageContent):
                try:
                    segs.append(self._image_from_path(path))
                except Exception:
                    logger.exception("Failed to prepare image segment for %s", path)
                    if self.cfg.send.show_download_fail_tip:
                        segs.append(Plain("此项媒体处理失败"))
            elif isinstance(cont, GraphicsContent):
                try:
                    segs.append(self._image_from_path(path))
                    if cont.text:
                        segs.append(Plain(cont.text))
                    if cont.alt:
                        segs.append(Plain(cont.alt))
                except Exception:
                    logger.exception("Failed to prepare graphics segment for %s", path)
                    if self.cfg.send.show_download_fail_tip:
                        segs.append(Plain("此项媒体处理失败"))

        # 重媒体
        for cont in plan["heavy"]:
            path, error = outcome(cont)
            if path is None or not path.is_file():
                if self.cfg.send.show_download_fail_tip:
                    if isinstance(error, DurationLimitException):
                        segs.append(Plain("此项媒体超过时长限制"))
                    elif isinstance(error, SizeLimitException):
                        segs.append(Plain("此项媒体超过大小限制"))
                    else:
                        segs.append(Plain("此项媒体下载失败"))
                continue

            try:
                match cont:
                    case VideoContent() | DynamicContent():
                        path = await transcode_video_audio_to_lc(path)
                        segs.append(self._video_from_path(path))
                    case AudioContent():
                        if self.cfg.send.audio_to_file:
                            send_path = await self._audio_send_path(path, cont.title)
                            segs.append(
                                File(name=send_path.name, file=self._to_file_uri(send_path))
                            )
                        else:
                            segs.append(self._record_from_path(path))
                    case FileContent():
                        segs.append(File(name=path.name, file=self._to_file_uri(path)))
            except Exception:
                logger.exception("Failed to prepare parser media segment for %s", path)
                if self.cfg.send.show_download_fail_tip:
                    segs.append(Plain("此项媒体处理失败"))

        return segs

    async def _audio_send_path(self, path: Path, title: str) -> Path:
        """QQ 侧显示文件自身名字，发送前物理改名（移动而非拷贝）。"""
        if not title:
            return path
        try:
            target = path.with_name(self._safe_filename(title))
            if target != path:
                await asyncio.to_thread(shutil.move, str(path), str(target))
                return target
        except OSError as exc:
            logger.warning(f"音频重命名失败: {exc}")
        return path

    def _merge_segments_if_needed(
        self,
        event: AstrMessageEvent,
        segs: list[BaseMessageComponent],
        force_merge: bool,
    ) -> list[BaseMessageComponent]:
        if (
            not force_merge
            or not segs
            or not isinstance(event, AiocqhttpMessageEvent)
        ):
            return segs
        nodes = Nodes([])
        self_id = event.get_self_id()
        for seg in segs:
            nodes.nodes.append(Node(uin=self_id, name="解析器", content=[seg]))
        return [nodes]

    @staticmethod
    def _build_text_fallback(result: ParseResult) -> list[BaseMessageComponent]:
        lines: list[str] = []
        if result.header:
            lines.append(result.header)
        if result.text:
            lines.append(result.text)
        elif result.extra.get("info"):
            lines.append(str(result.extra["info"]))
        text = "\n".join(line for line in lines if line).strip()
        return [Plain(text)] if text else []

    def _resolve_groups(self, result: ParseResult) -> list[SendGroup]:
        if result.send_groups:
            return result.send_groups
        return [SendGroup(contents=list(MessageSender._iter_contents(result)))]

    async def _send_group(
        self,
        event: AstrMessageEvent,
        result: ParseResult,
        group: SendGroup,
    ) -> bool:
        plan = self._build_send_plan(
            result,
            group.contents,
            force_merge_override=group.force_merge,
            render_card_override=group.render_card,
        )
        card_sent = await self._send_preview_card(event, result, plan)
        segs = await self._build_segments(result, plan)
        segs = self._merge_segments_if_needed(event, segs, plan["force_merge"])
        if not segs:
            return card_sent
        try:
            await event.send(event.chain_result(segs))
            return True
        except Exception as e:
            seg_meta = self._collect_seg_meta(segs)
            logger.error(f"发送解析结果失败： error={e}, segments={seg_meta}")
            return False

    @staticmethod
    def _collect_seg_meta(segs: list[BaseMessageComponent]) -> list[dict[str, str]]:
        meta: list[dict[str, str]] = []
        for seg in segs:
            item = {"type": seg.__class__.__name__}
            for attr in ("file", "path", "url"):
                value = getattr(seg, attr, None)
                if value:
                    item["media"] = str(value)
                    break
            meta.append(item)
        return meta

    async def send_parse_result(
        self,
        event: AstrMessageEvent,
        result: ParseResult,
    ) -> bool:
        groups = self._resolve_groups(result)
        sent = False
        for group in groups:
            sent = await self._send_group(event, result, group) or sent

        if not sent:
            segs = self._build_text_fallback(result)
            if not segs:
                logger.warning("发送结果为空，不执行发送")
                return False
            try:
                await event.send(event.chain_result(segs))
                return True
            except Exception as e:
                seg_meta = self._collect_seg_meta(segs)
                logger.error(f"发送解析结果失败： error={e}, segments={seg_meta}")
        return sent