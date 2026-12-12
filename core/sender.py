"""Deliver parsed results to chat."""

import asyncio
import base64
import copy
import re
import shutil
from contextlib import aclosing
from itertools import chain
from pathlib import Path
from tempfile import mkdtemp
from typing import NamedTuple

import botpy.message
from botpy.http import Route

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
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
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
from .long_text import split_forward_text
from .service import ParserService
from .utils.selection import SearchSelectionManager
from .utils.transcode import transcode_video_audio_to_lc


class CardReport(NamedTuple):
    """预览卡片的发送结果，以及卡面究竟呈现了哪些内容。

    - ``sent``：卡片是否成功发出
    - ``texts``：卡上出现过的正文片段（整段比对用）
    - ``graphics``：配文是否随图逐张渲染到了卡上
    - ``complete``：卡上是否已含完整正文（未被截断）
    """

    sent: bool
    texts: tuple[str, ...]
    graphics: bool
    complete: bool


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
        # 搜索候选的选择状态：按「会话 + 发送者」维护，支持撤回与互斥
        self.search_selections = SearchSelectionManager(self.recall_search_candidates)

    async def send_search_candidates(
        self, event: AstrMessageEvent, image_bytes: bytes
    ) -> str | int | None:
        """Send a search candidate image and return its message ID when available"""
        if isinstance(event, AiocqhttpMessageEvent):
            payload: dict = {
                "message": [
                    {
                        "type": "image",
                        "data": {
                            "file": f"base64://{base64.b64encode(image_bytes).decode()}"
                        },
                    }
                ]
            }
            if event.is_private_chat():
                payload["user_id"] = event.get_sender_id()
                action = "send_private_msg"
            else:
                payload["group_id"] = event.get_group_id()
                action = "send_group_msg"
            response = await event.bot.api.call_action(action, **payload)
            message_id = (
                response.get("message_id") if isinstance(response, dict) else None
            )
            return message_id if isinstance(message_id, (str, int)) else None

        if isinstance(event, QQOfficialMessageEvent):
            platform = getattr(event.bot, "platform", None)
            if platform is None:
                await event.send(event.chain_result([Image.fromBytes(image_bytes)]))
                return None
            await platform.send_by_session(
                event.session,
                event.chain_result([Image.fromBytes(image_bytes)]),
            )
            message_ids = getattr(platform, "_session_last_message_id", {})
            message_id = message_ids.get(event.session_id)
            return message_id if isinstance(message_id, (str, int)) else None

        await event.send(event.chain_result([Image.fromBytes(image_bytes)]))
        return None

    async def recall_search_candidates(
        self, event: AstrMessageEvent, message_id: str | int | None
    ) -> None:
        """Recall a selected candidate message on supported adapters."""
        if not self.cfg.search.recall_results or message_id is None:
            return
        try:
            if isinstance(event, AiocqhttpMessageEvent):
                await event.bot.delete_msg(message_id=int(message_id))
            elif isinstance(event, QQOfficialMessageEvent):
                source = getattr(event.message_obj, "raw_message", None)
                route_path = None
                route_params = {}
                if isinstance(source, botpy.message.GroupMessage):
                    route_path = "/v2/groups/{group_openid}/messages/{message_id}"
                    route_params["group_openid"] = source.group_openid
                elif isinstance(source, botpy.message.C2CMessage):
                    route_path = "/v2/users/{openid}/messages/{message_id}"
                    route_params["openid"] = source.author.user_openid
                elif isinstance(source, botpy.message.DirectMessage):
                    route_path = "/dms/{guild_id}/messages/{message_id}"
                    route_params["guild_id"] = source.guild_id
                elif isinstance(source, botpy.message.Message):
                    await event.bot.api.recall_message(
                        channel_id=source.channel_id,
                        message_id=str(message_id),
                    )
                    return

                if route_path:
                    await event.bot.api._http.request(
                        Route(
                            "DELETE",
                            route_path,
                            message_id=str(message_id),
                            **route_params,
                        )
                    )
        except Exception as exc:
            logger.warning("Failed to recall parser search candidates: %s", exc)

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
        allow_card: bool = True,
    ) -> dict:
        """只做策略决策，不做 IO。

        allow_card 由调用方按「第几组」决定：显式分组时只在首组出卡片，
        后续组不再重复渲染。
        """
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

        has_text = bool(
            (result.title or "").strip()
            or (result.text or "").strip()
            or any(
                isinstance(cont, TextContent) and cont.text.strip() for cont in light
            )
        )
        has_visual = any(
            isinstance(cont, (ImageContent, GraphicsContent)) for cont in light
        )
        is_single_heavy = len(heavy) == 1 and not light

        # 统一开关 send.render_card 是总闸：
        # - 关闭时一律不出卡片（上游式）
        # - 打开时按 fork 行为——有正文或图片就出卡片，单条重媒体也保留
        # 显式分组（send_groups）不再阻止首组出卡：v2 的分组用于分页与正文
        # 分离，和 fork 的「卡片组」语义不同，卡片统一由首组负责。
        if not self.cfg.send.render_card:
            render_card = False
        elif render_card_override is not None:
            render_card = render_card_override and allow_card
        elif not allow_card:
            render_card = False
        else:
            render_card = has_text or has_visual or is_single_heavy

        media_count = len(light) + len(heavy)
        # 与上游一致：总消息数达到或超过阈值时合并转发（例如阈值 2 时「卡片 + 1 视频」也合并）。
        force_merge = (media_count + (1 if render_card else 0)) >= self.cfg.send.forward_threshold
        if force_merge_override is not None:
            force_merge = force_merge_override

        return {
            "light": light,
            "heavy": heavy,
            "render_card": render_card,
            # 卡片始终单独发送，不塞进合并转发；合并只针对媒体
            "preview_card": render_card,
            "force_merge": force_merge,
        }

    _PLATFORM_NOUN = {
        "douyin": "作品",
        "kuaishou": "作品",
        "xiaohongshu": "笔记",
        "weibo": "微博",
        "qzone": "说说",
        "xiaoheihe": "帖子",
        "acfun": "动态",
        "tiktok": "视频",
        "shipinhao": "视频",
        "ncm": "笔记",
        "x": "推文",
        "bilibili": "动态",
    }
    """无正文时占位说明里的称呼，按平台习惯取名。"""

    @classmethod
    def _media_placeholder(cls, result: ParseResult, plan: dict) -> str:
        """正文为空但有媒体时补一句说明，避免卡片只剩作者与时间。"""
        contents = list(plan["light"]) + list(plan["heavy"])
        images = sum(
            isinstance(cont, (ImageContent, GraphicsContent)) for cont in contents
        )
        videos = sum(isinstance(cont, VideoContent) for cont in contents)
        noun = cls._PLATFORM_NOUN.get(result.platform.name, "内容")
        if images and videos:
            return f"（本条{noun}没有文字，共 {images} 张图片、{videos} 个视频）"
        if images:
            return f"（本条{noun}没有文字，共 {images} 张图片）"
        if videos:
            return f"（本条{noun}没有文字，仅含视频）"
        return ""

    async def _send_preview_card(
        self,
        event: AstrMessageEvent,
        result: ParseResult,
        plan: dict,
    ) -> CardReport:
        """发送预览卡片，并回报卡片究竟吃掉了哪些正文。

        返回值告诉调用方两件事：卡片是否发出、卡上出现了哪些文字，
        调用方据此跳过重复内容，避免「卡片已显示全文、卡外再发一遍」。
        """
        if not plan["preview_card"]:
            return CardReport(False, (), False, False)
        # 以解析器原本给出的标题/正文为准。回填的占位文字不算「卡上已有」，
        # 否则正文只存在于 TextContent 的平台会少发一条消息。
        rendered = self._rendered_parts(result)
        if not (result.title or "").strip() and not (result.text or "").strip():
            # 有些平台把正文放进 TextContent（长文分片、正文主体），
            # 卡片用的副本要回填，否则卡片只剩作者和时间。
            card_text = "\n".join(
                cont.text
                for cont in plan["light"]
                if isinstance(cont, TextContent) and cont.text.strip()
            ).strip()
            placeholder = card_text or self._media_placeholder(result, plan)
            if placeholder:
                # 只改卡片用的副本，正文发送流程仍按原结果走
                result = copy.copy(result)
                if card_text:
                    result.text = card_text
                else:
                    result.title = placeholder
        image_path = await self.renderer.render_card(result)
        if not image_path:
            logger.warning("预览卡片渲染失败，跳过发送")
            return CardReport(False, (), False, False)
        graphics = self._card_renders_graphics(result)
        # 卡片被截断时只是预览，后面转发的正文（哪怕开头与预览相同）必须照发
        complete = not result.card_truncated
        try:
            await event.send(event.chain_result([self._image_from_path(image_path)]))
            return CardReport(True, rendered, graphics, complete)
        except Exception as exc:
            logger.error(f"预览卡片发送失败: {type(exc).__name__}: {exc!r}")
            return CardReport(False, (), False, False)

    @staticmethod
    def _rendered_parts(result: ParseResult) -> tuple[str, ...]:
        """卡片上出现过的正文片段：标题与正文各算一段。"""
        parts = []
        for value in (result.title, result.text):
            text = (value or "").strip()
            if text:
                parts.append(text)
        return tuple(parts)

    def _card_renders_graphics(self, result: ParseResult) -> bool:
        """卡片是否逐张渲染了 GraphicsContent 的配文。

        渲染器只有在没有任何 ImageContent、也没有视频封面时才会走图文分支，
        其余情况配文不会出现在卡上，发送时就得照常补发。
        """
        # 本次渲染有配图失败时，卡上的配文不完整，卡外必须补发。
        if getattr(self.renderer, "card_media_failed", False):
            return False
        if result.img_contents:
            return False
        return not any(
            isinstance(cont, VideoContent) and cont.cover is not None
            for cont in result.contents
        )

    @staticmethod
    def _shown_in_card(rendered: tuple[str, ...], text: str) -> bool:
        """这段文字是否已随卡片完整出现过。

        allcpp 这类平台把同一段正文既写进 ``result.text`` 又塞进 ``contents``，
        卡片渲染了前者，发送时后者会再发一遍。这里用「整段完全相同」判断，
        而不是子串包含——知乎、小黑盒在卡片截断后转发的第一段正文，内容正是
        卡片预览的开头，用子串判断会把真正的转发正文误删。
        """
        stripped = text.strip()
        return bool(stripped) and stripped in rendered

    def _result_text_segments(
        self,
        result: ParseResult,
        plan: dict,
        card: CardReport | None,
    ) -> list[BaseMessageComponent]:
        """把只写在 ``result.title/text`` 里的正文补成普通消息段。

        卡片关闭或渲染失败时，发送流程原先只遍历 ``contents``，导致这些平台的
        标题和正文完全丢失。这里同时避开三种重复：卡面已完整呈现的、与
        ``TextContent`` 完全相同的，以及 title 与 text 自身重复的。
        """
        rendered = card.texts if card and card.sent and card.complete else ()
        inline_texts = {
            cont.text.strip()
            for cont in plan["light"]
            if isinstance(cont, TextContent) and cont.text.strip()
        }
        parts: list[str] = []
        # 长文规则已把完整正文放进 contents/send_groups，result.text 只是卡片预览，
        # 再补发会重复一遍正文开头。
        values = (result.title,) if result.card_truncated else (
            result.title,
            result.text,
        )
        for value in values:
            text = (value or "").strip()
            if not text or text in inline_texts or text in parts:
                continue
            if rendered and self._shown_in_card(rendered, text):
                continue
            parts.append(text)
        return [Plain(text) for text in parts]

    async def _build_segments(
        self,
        result: ParseResult,
        plan: dict,
        *,
        card: CardReport | None = None,
    ) -> list[BaseMessageComponent]:
        segs: list[BaseMessageComponent] = []
        in_card = bool(card and card.sent)
        rendered = card.texts if card and card.complete else ()
        graphics_in_card = bool(card and card.sent and card.complete and card.graphics)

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
                if cont.text and not (
                    in_card and self._shown_in_card(rendered, cont.text)
                ):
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
                    image_seg = self._image_from_path(path)
                    # 配文与图注确实出现在卡上时不再重复输出，否则「带全文的卡片」
                    # 后面会跟一遍同样的文字；先文字后图片，切链时配文才能跟定自己的图。
                    if cont.text and not (in_card and graphics_in_card):
                        segs.append(Plain(cont.text))
                    if cont.alt and not (in_card and graphics_in_card):
                        segs.append(Plain(cont.alt))
                    segs.append(image_seg)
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
        """Copy the cached audio to a uniquely named file for display.

        QQ 显示的是文件自身名字，但直接移动缓存文件会让同名歌曲互相覆盖，
        无后缀标题会发出无后缀文件，改名后的文件也脱离原缓存的清理范围。
        因此保留缓存原件，只复制到独立子目录。
        """
        if not title:
            return path
        safe_name = self._safe_filename(title)
        if not Path(safe_name).suffix:
            safe_name = f"{safe_name}{path.suffix or '.mp3'}"
        try:
            send_dir = Path(mkdtemp(prefix="parser_audio_", dir=path.parent))
            target = send_dir / safe_name
            await asyncio.to_thread(shutil.copy2, str(path), str(target))
            return target
        except OSError as exc:
            logger.warning(f"音频复制失败，使用缓存文件原名: {exc}")
        return path

    def _split_media_chains(
        self,
        segs: list[BaseMessageComponent],
    ) -> list[list[BaseMessageComponent]]:
        """将扁平消息段按媒体切分为多条消息链：每条链最多包含一个媒体。"""
        chains: list[list[BaseMessageComponent]] = []
        chain: list[BaseMessageComponent] = []
        has_media = False
        for seg in segs:
            is_media = isinstance(seg, (Image, Video, Record, File))
            if is_media and has_media:
                chains.append(chain)
                chain = []
                has_media = False
            chain.append(seg)
            has_media = has_media or is_media
        if chain:
            chains.append(chain)
        return chains

    @staticmethod
    def _text_limit_for(event: AstrMessageEvent) -> int:
        """Approximate per-message text limits for non-OneBot adapters."""
        name = type(event).__name__.lower()
        if "telegram" in name:
            return 4000
        if "discord" in name:
            return 1900
        if "slack" in name:
            return 3500
        if "qqofficial" in name:
            return 2000
        return 3000

    def _split_long_text_chains(
        self,
        event: AstrMessageEvent,
        chains: list[list[BaseMessageComponent]],
    ) -> list[list[BaseMessageComponent]]:
        """Split oversized plain-text chains for non-QQ adapters.

        OneBot uses merged forward nodes, where the per-node limit is handled
        elsewhere. Other adapters would receive one huge message and reject it,
        so long text is broken into independent chains before sending.
        """
        limit = self._text_limit_for(event)
        split_chains: list[list[BaseMessageComponent]] = []
        for chain in chains:
            current: list[BaseMessageComponent] = []
            for seg in chain:
                if isinstance(seg, Plain) and len(seg.text) > limit:
                    if current:
                        split_chains.append(current)
                        current = []
                    for piece in split_forward_text(seg.text, limit):
                        split_chains.append([Plain(piece)])
                    continue
                current.append(seg)
            if current:
                split_chains.append(current)
        return split_chains

    def _merge_segments_if_needed(
        self,
        event: AstrMessageEvent,
        segs: list[BaseMessageComponent],
        force_merge: bool,
    ) -> list[list[BaseMessageComponent]]:
        if not segs:
            return []
        if (
            not force_merge
            or not isinstance(event, AiocqhttpMessageEvent)
        ):
            chains = self._split_media_chains(segs)
            if isinstance(event, AiocqhttpMessageEvent):
                return chains
            return self._split_long_text_chains(event, chains)
        nodes = Nodes([])
        self_id = event.get_self_id()
        for seg in segs:
            nodes.nodes.append(Node(uin=self_id, name="解析器", content=[seg]))
        return [[nodes]]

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
        *,
        allow_card: bool = True,
        include_result_text: bool = False,
    ) -> bool:
        # 组内可携带独立的卡片内容（如 Pixiv 小说的原文卡 / 译文卡）
        card_result = group.card or result
        plan = self._build_send_plan(
            card_result,
            group.contents,
            force_merge_override=group.forward,
            render_card_override=group.render_card,
            allow_card=allow_card,
        )
        card = await self._send_preview_card(event, card_result, plan)
        # 卡片成功发出后，卡内已渲染过的正文不再重复发送
        segs = await self._build_segments(result, plan, card=card)
        if include_result_text:
            # 不开卡片（或卡片渲染失败）时，result.title/text 原本只在卡片里出现，
            # 必须在消息里补发，否则微博/抖音/X 等平台只剩图片。
            segs = self._result_text_segments(result, plan, card) + segs
        chains = self._merge_segments_if_needed(event, segs, plan["force_merge"])
        if not chains:
            return card.sent
        sent = False
        for chain in chains:
            try:
                await event.send(event.chain_result(chain))
                sent = True
            except Exception as e:
                seg_meta = self._collect_seg_meta(chain)
                logger.error(f"发送解析结果失败： error={e}, segments={seg_meta}")
        return sent or card.sent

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

    async def _send_notice(self, event: AstrMessageEvent, result: ParseResult) -> None:
        """发送解析器挂在 ``extra["send_notice"]`` 上的一句提示。

        目前只有音乐降级用：所选音质拿不到时先说一句，再发音频文件。
        提示单独一条、失败不影响后续媒体发送。
        """
        notice = (result.extra or {}).get("send_notice")
        if not isinstance(notice, str) or not notice.strip():
            return
        try:
            await event.send(event.chain_result([Plain(notice.strip())]))
        except Exception as exc:
            logger.warning(f"发送解析提示失败: {exc}")

    async def send_parse_result(
        self,
        event: AstrMessageEvent,
        result: ParseResult,
    ) -> bool:
        await self._send_notice(event, result)
        groups = self._resolve_groups(result)
        sent = False
        for index, group in enumerate(groups):
            # 首组默认出卡；后续组仅在显式要求（render_card=True 或自带卡片内容）时出，
            # 以支持 Pixiv 小说「原文卡 + 译文卡」这类多卡片场景
            allow_card = (
                index == 0 or group.render_card is True or group.card is not None
            )
            # 分组显式声明「只发媒体」（如网易云/QQ 音乐单曲）时，不再把
            # result.title/text 补成单独消息：群里只会看到音频文件本身。
            include_text = (
                index == 0 and group.card is None and group.send_text is not False
            )
            sent = (
                await self._send_group(
                    event,
                    result,
                    group,
                    allow_card=allow_card,
                    include_result_text=include_text,
                )
                or sent
            )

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