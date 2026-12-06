"""Deliver parsed results to chat."""

from contextlib import aclosing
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
    TextContent,
    VideoContent,
)
from .service import ParserService
from .utils.transcode import transcode_video_audio_to_lc


class MessageSender:
    """
    消息发送器

    Convert parsed media into message components and send them.

    Parsing and content selection are handled by the parser service.
    """

    def __init__(self, config: PluginConfig, service: ParserService):
        self.cfg = config
        self.service = service
        self.renderer = service.renderer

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
        if result.send_groups:
            for group in result.send_groups:
                yield from group.contents
        else:
            yield from result.contents
        if result.repost and not result.send_groups:
            yield from MessageSender._iter_contents(result.repost)

    async def _build_segments(
        self,
        result: ParseResult,
        contents,
    ) -> list[BaseMessageComponent]:
        """Build chat segments in send order, skipping failed attachments.

        Args:
            result: Parsed content containing the media sources.
            contents: The parser's ordered content.

        Returns:
            The prepared chat segments, including optional failure notices.
        """
        segs: list[BaseMessageComponent] = []

        if self.cfg.send.render_card:
            try:
                if image_path := await self.renderer.render_card(result):
                    segs.append(self._image_from_path(image_path))
            except Exception:
                logger.exception("Failed to prepare parser preview card")

        sources = (content for content in contents if isinstance(content, MediaSource))
        async with aclosing(
            self.service.load_media(result, sources=sources)
        ) as updates:
            loaded = {update.source: update async for update in updates}

        for cont in contents:
            if isinstance(cont, TextContent):
                if cont.text:
                    segs.append(Plain(cont.text))
                continue
            if not isinstance(cont, MediaSource):
                continue

            update = loaded[cont.origin]
            if (path := update.path) is None:
                if not self.cfg.send.show_download_fail_tip:
                    continue
                if isinstance(cont, (ImageContent, GraphicsContent)) and isinstance(
                    update.error, (DownloadLimitException, ZeroSizeException)
                ):
                    continue
                match update.error:
                    case DurationLimitException():
                        segs.append(Plain("此项媒体超过时长限制"))
                    case SizeLimitException():
                        segs.append(Plain("此项媒体超过大小限制"))
                    case _:
                        segs.append(Plain("此项媒体下载失败"))
                continue

            try:
                # A file may have been cleaned up while other attachments loaded.
                if not path.is_file():
                    raise FileNotFoundError(path)
                match cont:
                    case ImageContent():
                        segs.append(self._image_from_path(path))
                    case GraphicsContent():
                        segs.append(self._image_from_path(path))
                        if cont.text:
                            segs.append(Plain(cont.text))
                        if cont.alt:
                            segs.append(Plain(cont.alt))
                    case VideoContent() | DynamicContent():
                        path = await transcode_video_audio_to_lc(path)
                        segs.append(self._video_from_path(path))
                    case AudioContent():
                        segs.append(
                            File(name=path.name, file=self._to_file_uri(path))
                            if self.cfg.send.audio_to_file
                            else self._record_from_path(path)
                        )
                    case FileContent():
                        segs.append(File(name=path.name, file=self._to_file_uri(path)))
            except Exception:
                logger.exception("Failed to prepare parser media segment for %s", path)
                if self.cfg.send.show_download_fail_tip:
                    segs.append(Plain("此项媒体处理失败"))

        return segs

    def _merge_segments_if_needed(
        self,
        event: AstrMessageEvent,
        segs: list[BaseMessageComponent],
    ) -> list[BaseMessageComponent]:
        if (
            not isinstance(event, AiocqhttpMessageEvent)
            or len(segs) <= self.cfg.send.forward_threshold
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

    @staticmethod
    def _collect_seg_meta(segs: list[BaseMessageComponent]) -> list[dict[str, str]]:
        """提取消息段元信息，用于失败日志定位。"""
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
        contents = list(self._iter_contents(result))
        segs = await self._build_segments(result, contents)
        if not segs:
            segs = self._build_text_fallback(result)
        if not segs:
            logger.warning("发送结果为空，不执行发送")
            return False

        segs = self._merge_segments_if_needed(event, segs)
        try:
            await event.send(event.chain_result(segs))
            return True
        except Exception as e:
            seg_meta = self._collect_seg_meta(segs)
            logger.error(f"发送解析结果失败： error={e}, segments={seg_meta}")
            return False
