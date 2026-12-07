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
    SendGroup,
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
        *,
        render_card: bool,
    ) -> list[BaseMessageComponent]:
        """Build chat segments in send order, skipping failed attachments.

        Args:
            result: Parsed content containing the media sources.
            contents: The parser's ordered content.
            render_card: Whether to prepend the result preview card.

        Returns:
            The prepared chat segments, including optional failure notices.
        """
        segs: list[BaseMessageComponent] = []

        if render_card:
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

    def _merge_chains_if_needed(
        self,
        event: AstrMessageEvent,
        chains: list[list[BaseMessageComponent]],
        forward: bool = False,
    ) -> list[list[BaseMessageComponent]]:
        if not isinstance(event, AiocqhttpMessageEvent) or not (
            forward or len(chains) >= self.cfg.send.forward_threshold
        ):
            return chains

        nodes = Nodes([])
        self_id = event.get_self_id()
        for chain in chains:
            nodes.nodes.append(Node(uin=self_id, name="解析器", content=chain))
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
        groups = result.send_groups or [
            SendGroup(contents=list(self._iter_contents(result)))
        ]
        delivery_chains: list[tuple[SendGroup, list[list[BaseMessageComponent]]]] = []
        for index, group in enumerate(groups):
            render_card = group.render or (index == 0 and self.cfg.send.render_card)
            segs = await self._build_segments(
                result, group.contents, render_card=render_card
            )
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
            if chains:
                delivery_chains.append((group, chains))

        if not delivery_chains:
            if fallback := self._build_text_fallback(result):
                delivery_chains.append((SendGroup(), [fallback]))
        if not delivery_chains:
            logger.warning("Parser result is empty. Skipping send.")
            return False

        message_count = sum(len(chains) for _, chains in delivery_chains)
        if (
            isinstance(event, AiocqhttpMessageEvent)
            and message_count >= self.cfg.send.forward_threshold
        ):
            all_chains = [chain for _, chains in delivery_chains for chain in chains]
            delivery_chains = [(SendGroup(forward=True), all_chains)]

        all_sent = True
        for group, chains in delivery_chains:
            chains = self._merge_chains_if_needed(event, chains, group.forward)
            for chain in chains:
                try:
                    await event.send(event.chain_result(chain))
                except Exception as e:
                    seg_meta = self._collect_seg_meta(chain)
                    logger.error(
                        f"Failed to send parser result: {e}, segments={seg_meta}"
                    )
                    all_sent = False
        return all_sent
