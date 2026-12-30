"""Deliver parsed results to chat."""

import asyncio
import base64
import json
import os
import re
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import aclosing
from dataclasses import dataclass, replace
from itertools import batched
from pathlib import Path
from uuid import uuid4

import botpy.message
from botpy.http import Route

from astrbot.api import logger
from astrbot.core.message.message_event_result import MessageChain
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
    ParseException,
    SizeLimitException,
    ZeroSizeException,
)
from .long_text import (
    build_forwarded_contents,
    build_truncated_card_post,
    extract_post_body,
)
from .models import (
    AudioContent,
    Content,
    FileContent,
    GalleryContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    LiveRoomContent,
    MarkdownContent,
    MediaContent,
    MediaSource,
    MediaUpdate,
    PollContent,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from .renderer import PostCardRenderer
from .service import ParserService
from .utils.chat import (
    format_chat_comments,
    format_live_details,
    format_post_markdown,
    iter_chat_contents,
    live_preview,
)
from .utils.counts import interaction_count_labels
from .utils.live_photo import combine_live_photos
from .utils.transcode import transcode_video_audio_to_lc


PARSER_CARD_ID_FILE = "parser_card_msg_ids.json"
PARSER_CARD_ID_KEEP = 2000


def _remember_card_message_id(message_id) -> None:
    """Record a parser card message id (used to ignore quote-reply auto-wake)."""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        path = os.path.join(get_astrbot_data_path(), PARSER_CARD_ID_FILE)
        try:
            with open(path, "r", encoding="utf-8") as f:
                ids = json.load(f)
            if not isinstance(ids, list):
                ids = []
        except Exception:
            ids = []
        mid = str(message_id)
        if mid not in ids:
            ids.append(mid)
        ids = [str(x) for x in ids[-PARSER_CARD_ID_KEEP:]]
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ids, f)
        os.replace(tmp, path)
    except Exception as exc:
        logger.debug(f"Remember parser card message id failed: {exc}")


@dataclass(frozen=True, slots=True)
class _MarkdownAttachment:
    file: File
    post: Post


class MessageSender:
    """消息发送器"""

    MAX_SHORT_CAPTION_LENGTH = 120

    def __init__(
        self,
        config: PluginConfig,
        service: ParserService,
        renderer: PostCardRenderer,
    ):
        self.cfg = config
        self.service = service
        self.renderer = renderer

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
        """Recall a candidate menu after delivery or replacement.

        Args:
            event: The event that opened the candidate menu.
            message_id: The candidate message ID, if the adapter provided one.
        """
        if not self.cfg.send.recall_results or message_id is None:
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

    def _to_file_uri(self, path: Path) -> str:
        if not path.is_absolute():
            path = path.resolve()
        return path.as_uri()

    @staticmethod
    def _image_from_path(path: Path) -> Image:
        return Image.fromFileSystem(str(path))

    @staticmethod
    async def _video_from_path(path: Path, event: AstrMessageEvent) -> Video:
        playable = await transcode_video_audio_to_lc(path)
        if playable != path:
            event.track_temporary_local_file(str(playable))
        return Video.fromFileSystem(str(playable))

    async def _media_segment(
        self, item: MediaContent, path: Path, event: AstrMessageEvent
    ) -> Image | Video | File:
        if not path.is_file():
            raise FileNotFoundError(path)
        match item:
            case ImageContent():
                return self._image_from_path(path)
            case VideoContent() | LivePhotoContent():
                return await self._video_from_path(path, event)
            case AudioContent() | FileContent():
                return File(
                    name=item.source.download_filename or path.name,
                    file=self._to_file_uri(path),
                )
        raise TypeError(f"Unsupported chat attachment: {type(item).__name__}")

    @staticmethod
    def _preview_source(item: Content | None) -> MediaSource | None:
        match item:
            case (
                ImageContent(source=source)
                | AudioContent(cover=source)
                | VideoContent(cover=source)
            ):
                return source
            case LivePhotoContent(preview=ImageContent(source=source)):
                return source
        return None

    async def _load_source(
        self, source: MediaSource, *, timeout: float | None = None
    ) -> MediaUpdate:
        async with aclosing(
            self.service.load_media(sources=(source,), timeout=timeout)
        ) as updates:
            return await anext(updates)

    async def _prepare_contents(
        self, contents: Sequence[Content]
    ) -> tuple[list[Content], set[int]]:
        items: list[Content] = []
        attachment_images: set[int] = set()
        for content in contents:
            if not isinstance(content, GalleryContent):
                items.append(content)
                continue
            soundtrack = content.background_audio
            clips = [
                item for item in content.items if isinstance(item, LivePhotoContent)
            ]
            if soundtrack and clips and len(clips) == len(content.items):
                video = combine_live_photos(
                    [clip.source for clip in clips],
                    cache_dir=self.cfg.temp_dir,
                    cover=next(
                        (clip.preview for clip in clips if clip.preview is not None),
                        None,
                    ),
                    background_audio=soundtrack,
                    background_start=content.background_start,
                )
                update = await self._load_source(
                    video.source, timeout=self.cfg.network.download_timeout
                )
                if update.path is not None:
                    items.append(video)
                    continue
            for entry in content.items:
                if isinstance(entry, ImageContent):
                    attachment_images.add(id(entry))
                items.append(entry)
        return items, attachment_images

    async def _build_segments(
        self,
        contents: Sequence[Content],
        *,
        event: AstrMessageEvent,
        covered_content_ids: frozenset[int] = frozenset(),
        covered_images: frozenset[MediaSource] = frozenset(),
        attachment_images: set[int] | None = None,
        attached_image_paths: set[Path] | None = None,
        post_cover: MediaSource | None = None,
        style_image: bool = False,
    ) -> list[BaseMessageComponent]:
        """Build chat segments in send order, skipping failed attachments.

        Args:
            contents: The parser's ordered content.
            event: Destination event that owns any transcoded copies.
            covered_content_ids: Components whose text is already visible in a card.
            covered_images: Media already visible in an information card.
            attachment_images: Image entries selected for independent delivery.
            attached_image_paths: Paths of image attachments already prepared for this post.
            post_cover: Cover to use when the selected video has no usable cover.
            style_image: Wrap a standalone single image in the rounded card frame.

        Returns:
            The prepared chat segments, including optional failure notices.
        """
        segs: list[BaseMessageComponent] = []
        attachment_images = attachment_images or set()

        sources: list[MediaSource] = []
        for content in contents:
            match content:
                case LiveRoomContent():
                    if (
                        preview := live_preview(content)
                    ) and preview.source not in covered_images:
                        sources.append(preview.source)
                case ImageContent(source=source) if id(content) in attachment_images:
                    sources.append(source)
                case LinkContent(preview=source) | ImageContent(source=source):
                    if source is not None and source not in covered_images:
                        sources.append(source)
                case StickerContent():
                    continue
                case MediaContent(source=source):
                    sources.append(source)
        async with aclosing(self.service.load_media(sources=sources)) as updates:
            loaded = {update.source: update async for update in updates}

        sent_images = set(covered_images)
        for cont in contents:
            if isinstance(cont, (TextContent, MarkdownContent)):
                if cont.text:
                    segs.append(Plain(cont.text))
                continue
            if isinstance(cont, LinkContent):
                if cont.preview is not None and cont.preview not in sent_images:
                    path = loaded[cont.preview].path
                    if path is not None and path.is_file():
                        segs.append(self._image_from_path(path))
                        sent_images.add(cont.preview)
                text = cont.url if id(cont) in covered_content_ids else cont.plain_text
                if text:
                    if segs and isinstance(segs[-1], Plain):
                        text = f"\n\n{text}"
                    segs.append(Plain(text))
                continue
            if isinstance(cont, PollContent):
                segs.append(Plain(cont.plain_text))
                continue
            if isinstance(cont, StickerContent):
                segs.append(Plain(cont.alt))
                continue
            if isinstance(cont, LiveRoomContent):
                if id(cont) not in covered_content_ids:
                    segs.append(Plain(format_live_details(cont)))
                if (
                    preview := live_preview(cont)
                ) and preview.source not in sent_images:
                    path = loaded[preview.source].path
                    if path is not None and path.is_file():
                        segs.append(self._image_from_path(path))
                        sent_images.add(preview.source)
                continue
            if isinstance(cont, VideoContent) and id(cont) not in covered_content_ids:
                summary = f"AI 总结\n{cont.ai_summary}" if cont.ai_summary else ""
                if text := "\n\n".join(filter(None, (cont.description, summary))):
                    if (
                        segs
                        and isinstance(segs[-1], Plain)
                        and not segs[-1].text.endswith("\n")
                    ):
                        text = f"\n\n{text}"
                    segs.append(Plain(text))
            if isinstance(cont, MediaContent):
                segs.extend(
                    await self._attachment_segments(
                        cont,
                        event,
                        loaded,
                        sent_images,
                        text_in_card=id(cont) in covered_content_ids,
                        image_in_card=(
                            isinstance(cont, ImageContent)
                            and cont.source in covered_images
                            and id(cont) not in attachment_images
                        ),
                        attached_image_paths=attached_image_paths,
                        post_cover=post_cover,
                        style_image=style_image,
                    )
                )

        return segs

    async def _attachment_segments(
        self,
        item: MediaContent,
        event: AstrMessageEvent,
        loaded: dict[MediaSource, MediaUpdate],
        sent_images: set[MediaSource],
        *,
        text_in_card: bool,
        image_in_card: bool,
        attached_image_paths: set[Path] | None,
        post_cover: MediaSource | None,
        style_image: bool = False,
    ) -> list[BaseMessageComponent]:
        description = ""
        if not text_in_card and isinstance(
            item, (AudioContent, FileContent, ImageContent)
        ):
            description = item.description.strip()
            if isinstance(item, AudioContent):
                description = "\n\n".join(
                    filter(None, (item.title, description, item.transcript))
                )
        caption: list[BaseMessageComponent] = (
            [Plain(f"\n{description}\n")] if description else []
        )
        if image_in_card:
            return caption

        update = loaded[item.source]
        path = update.path
        error = update.error
        if path is not None:
            if (
                isinstance(item, ImageContent)
                and attached_image_paths is not None
                and path in attached_image_paths
            ):
                return caption
            try:
                if (
                    style_image
                    and isinstance(item, ImageContent)
                    and self.renderer.uses_rounded_theme()
                ):
                    try:
                        styled = await self.renderer.style_standalone_image(path)
                        if styled != path:
                            event.track_temporary_local_file(str(styled))
                            path = styled
                    except Exception:
                        logger.exception("Failed to style parser standalone image")
                segment = await self._media_segment(item, path, event)
                if isinstance(item, ImageContent):
                    sent_images.add(item.source)
                    if attached_image_paths is not None:
                        attached_image_paths.add(path)
                return [segment, *caption]
            except Exception as exc:
                logger.exception("Failed to prepare parser media segment for %s", path)
                error = exc

        previews: tuple[MediaSource, ...] = ()
        silent_fallback = False
        if isinstance(item, LivePhotoContent) and item.preview:
            previews = (item.preview.source,)
            silent_fallback = True
        elif isinstance(item, VideoContent):
            previews = tuple(
                dict.fromkeys(
                    source for source in (item.cover, post_cover) if source is not None
                )
            )
            silent_fallback = item.animated

        segments: list[BaseMessageComponent] = []
        fallback_sent = False
        for preview in previews:
            if preview in sent_images:
                fallback_sent = True
                break
            if preview not in loaded:
                loaded[preview] = await self._load_source(preview)
            fallback = loaded[preview].path
            if fallback is not None and fallback.is_file():
                try:
                    segments.append(self._image_from_path(fallback))
                    sent_images.add(preview)
                    fallback_sent = True
                    break
                except Exception:
                    logger.exception("Failed to prepare media preview %s", fallback)

        if caption:
            segments.extend(caption)
        elif isinstance(item, ImageContent) and not text_in_card and item.alt:
            segments.append(Plain(f"\n{item.alt}\n"))
        if self.cfg.send.show_download_fail_tip and not (
            (silent_fallback and fallback_sent)
            or isinstance(item, ImageContent)
            and isinstance(error, (DownloadLimitException, ZeroSizeException))
        ):
            match error:
                case DurationLimitException():
                    segments.append(Plain("此项媒体时长超限"))
                case SizeLimitException():
                    segments.append(Plain("此项媒体大小超限"))
                case _ if path is not None:
                    segments.append(Plain("此项媒体处理失败"))
                case _:
                    segments.append(Plain("此项媒体下载失败"))
        return segments

    def _merge_chains_if_needed(
        self,
        event: AstrMessageEvent,
        chains: list[list[BaseMessageComponent]],
        *,
        node_name: str,
        force_forward: bool = False,
    ) -> list[list[BaseMessageComponent]]:
        """Merge batches according to chat delivery policy on aiocqhttp.

        Args:
            event: Chat event used to identify the adapter and sender.
            chains: Ordered message chains eligible to be sent together.
            node_name: Display name of the source platform.
            force_forward: Force merging into forward nodes even when below threshold.

        Returns:
            The chains to send, with one node per chain when merged.
        """
        if not isinstance(event, AiocqhttpMessageEvent):
            return chains
        if not force_forward and len(chains) < self.cfg.send.forward_threshold:
            return chains

        result: list[list[BaseMessageComponent]] = []
        self_id = event.get_self_id()
        for batch in batched(chains, max(1, self.cfg.send.forward_batch_size)):
            nodes = Nodes(
                [Node(uin=self_id, name=node_name, content=chain) for chain in batch]
            )
            result.append([nodes])
        return result

    @staticmethod
    def _collect_seg_meta(segs: list[BaseMessageComponent]) -> list[dict[str, str]]:
        """Extract message segment meta-information for failure log localization."""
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

    async def _prepare_markdown_attachment(
        self,
        event: AstrMessageEvent,
        post: Post,
        contents: list[Content],
        transcript_audio: AudioContent | None,
    ) -> tuple[list[Content], _MarkdownAttachment | None]:
        threshold = self.cfg.send.markdown_threshold
        if threshold <= 0:
            return contents, None
        if transcript_audio is not None and (
            sum(not char.isspace() for char in transcript_audio.transcript) >= threshold
        ):
            document_post = replace(
                post, contents=[*contents, TextContent(transcript_audio.transcript)]
            )
            remaining = [
                replace(transcript_audio, transcript="")
                if item is transcript_audio
                else item
                for item in contents
            ]
        elif (
            sum(
                sum(not char.isspace() for char in item.text)
                for item in contents
                if isinstance(item, (TextContent, MarkdownContent))
            )
            >= threshold
        ):
            document_post = post
            remaining = [
                item
                for item in contents
                if not isinstance(item, (TextContent, MarkdownContent))
            ]
        else:
            return contents, None

        document = format_post_markdown(document_post)
        path = self.cfg.temp_dir / f"post-{uuid4().hex}.md"
        event.track_temporary_local_file(str(path))
        try:
            await asyncio.to_thread(
                path.write_text, document, encoding="utf-8", newline="\n"
            )
        except OSError:
            path.unlink(missing_ok=True)
            logger.exception("Failed to write the post Markdown attachment")
            return contents, None

        title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", post.title)[:100].strip(" .")
        file = File(name=f"{title or '正文'}.md", file=self._to_file_uri(path))
        return remaining, _MarkdownAttachment(file, document_post)

    @staticmethod
    def _sections(contents: list[Content]) -> Iterator[list[Content]]:
        """Keep narrative blocks and independently playable attachments in order."""
        section: list[Content] = []
        has_attachment = False
        for item in contents:
            attachment = isinstance(
                item,
                (
                    GalleryContent,
                    VideoContent,
                    LivePhotoContent,
                    AudioContent,
                    FileContent,
                ),
            )
            if has_attachment and not attachment:
                yield section
                section = []
            section.append(item)
            has_attachment = attachment
        yield section

    @classmethod
    def _single_media(
        cls, contents: Sequence[Content]
    ) -> MediaContent | GalleryContent | None:
        caption_seen = False
        media = None
        for item in contents:
            if (
                isinstance(item, (TextContent, MarkdownContent))
                and not item.text.strip()
            ):
                continue
            if isinstance(item, TextContent):
                text = item.text.strip()
                if (
                    caption_seen
                    or len(text) > cls.MAX_SHORT_CAPTION_LENGTH
                    or len(text.splitlines()) != 1
                ):
                    return None
                caption_seen = True
                continue
            if media is not None:
                return None
            match item:
                case (
                    ImageContent()
                    | VideoContent()
                    | LivePhotoContent()
                    | AudioContent()
                    | FileContent()
                ):
                    media = item
                case GalleryContent(items=(entry,)) if (
                    item.background_audio is None
                    or isinstance(entry, (ImageContent, LivePhotoContent))
                ):
                    media = item
                case _:
                    return None
        return media

    @staticmethod
    def _split_chains(
        segments: Sequence[BaseMessageComponent],
    ) -> list[list[BaseMessageComponent]]:
        chains: list[list[BaseMessageComponent]] = []
        chain: list[BaseMessageComponent] = []
        has_image = False
        for segment in segments:
            if isinstance(segment, (Video, Record, File)):
                if chain:
                    chains.append(chain)
                    chain = []
                chains.append([segment])
                has_image = False
                continue
            is_image = isinstance(segment, Image)
            if is_image and has_image:
                chains.append(chain)
                chain = []
            chain.append(segment)
            has_image = has_image or is_image
        if chain:
            chains.append(chain)
        return chains

    async def _send_card(
        self,
        event: AstrMessageEvent,
        chain: list[BaseMessageComponent],
    ) -> Exception | None:
        """Send a rendered parser card and remember its message id.

        The message id is recorded in a small registry so AstrBot's wake check can
        ignore the auto-@ that QQ adds when someone quotes a parser card.
        Falls back to the normal send path on non-aiocqhttp platforms.
        """
        if isinstance(event, AiocqhttpMessageEvent):
            bot = getattr(event, "bot", None)
            api = getattr(bot, "api", None)
            call_action = getattr(api, "call_action", None)
            if callable(call_action):
                try:
                    messages = await AiocqhttpMessageEvent._parse_onebot_json(
                        MessageChain(chain)
                    )
                    if messages:
                        payload: dict = {"message": messages}
                        if event.is_private_chat():
                            payload["user_id"] = int(event.get_sender_id())
                            action = "send_private_msg"
                        else:
                            payload["group_id"] = int(event.get_group_id())
                            action = "send_group_msg"
                        response = await call_action(action, **payload)
                        if isinstance(response, dict) and isinstance(
                            response.get("message_id"), (str, int)
                        ):
                            _remember_card_message_id(response["message_id"])
                            event._has_send_oper = True
                            return None
                except Exception as exc:
                    logger.warning("Parser card direct send failed, fallback: %s", exc)
        return await self._send_chain(event, chain)

    async def _send_chain(
        self, event: AstrMessageEvent, chain: list[BaseMessageComponent]
    ) -> Exception | None:
        try:
            await event.send(event.chain_result(chain))
        except Exception as exc:
            logger.error(
                "Failed to send parser result: %s, segments=%s",
                exc,
                self._collect_seg_meta(chain),
            )
            return exc
        return None

    async def _send_media_only(
        self, event: AstrMessageEvent, post: Post, item: MediaContent | GalleryContent
    ) -> bool | None:
        if isinstance(item, GalleryContent):
            items, _ = await self._prepare_contents([item])
            if len(items) != 1 or not isinstance(items[0], MediaContent):
                return None
            item = items[0]
        sources = dict.fromkeys(
            source
            for source in (
                item.source,
                self._preview_source(item),
                post.cover.source if post.cover else None,
            )
            if source is not None
        )
        for source in sources:
            path = (await self._load_source(source)).path
            if path is None:
                continue
            try:
                segment = await self._media_segment(
                    item if source is item.source else ImageContent(source), path, event
                )
            except Exception:
                logger.exception("Failed to prepare media-only attachment")
                continue
            if await self._send_chains(event, post, [[segment]]):
                return True
        caption = next(
            (
                entry.text.strip()
                for entry in post.contents or ()
                if isinstance(entry, TextContent) and entry.text.strip()
            ),
            "",
        )
        text = (
            post.title.strip()
            or post.summary.strip()
            or caption
            or getattr(item, "title", "").strip()
            or getattr(item, "description", "").strip()
            or getattr(item, "alt", "").strip()
        )
        if not text and self.cfg.send.show_download_fail_tip:
            text = "此项媒体发送失败"
        return bool(text) and await self._send_chains(event, post, [[Plain(text)]])

    PIXIV_NOVEL_TRANSLATE_LIMIT = 6000

    async def _prepare_pixiv_novel_translation_txt(
        self,
        event: AstrMessageEvent,
        post: Post,
    ) -> File | None:
        """为 Pixiv 外文短篇小说（<= 6000 字）另附一份中文 .txt 译文。"""
        extra = post.extra or {}
        raw_novel = extra.get("pixiv_novel_text")
        if not isinstance(raw_novel, str) or not raw_novel.strip():
            return None
        translator = getattr(self.service, "translator", None)
        if translator is None or not getattr(translator, "card_enabled", False):
            return None
        from .parsers.pixiv import PixivHelper

        cleaned = PixivHelper.clean_novel_text(raw_novel).strip()
        if not cleaned or len(cleaned) > self.PIXIV_NOVEL_TRANSLATE_LIMIT:
            return None
        if not translator.needs_translation(cleaned, translator.target_language):
            return None
        try:
            translated = await translator.translate_text(cleaned)
        except Exception:
            logger.exception("Failed to translate Pixiv novel txt attachment")
            return None
        if translated is None or not translated.text.strip():
            return None

        novel_id = str(extra.get("pixiv_novel_id") or "").strip()
        safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", post.title or "")[:80].strip(
            " ."
        )
        base_name = safe_title or (f"pixiv_{novel_id}" if novel_id else "pixiv_novel")
        path = self.cfg.temp_dir / f"pixiv-novel-zh-{uuid4().hex}.txt"
        event.track_temporary_local_file(str(path))
        header = f"{post.title}\n\n" if post.title else ""
        content = f"{header}{translated.text.strip()}\n"
        try:
            await asyncio.to_thread(
                path.write_text, content, encoding="utf-8", newline="\n"
            )
        except OSError:
            path.unlink(missing_ok=True)
            logger.exception("Failed to write Pixiv novel translated txt attachment")
            return None
        return File(name=f"{base_name}_中文.txt", file=self._to_file_uri(path))

    async def _send_notice(self, event: AstrMessageEvent, post: Post) -> None:
        """发送解析器附带的提醒（如音质降级说明）；失败不阻断正文。"""
        notice = (post.extra or {}).get("send_notice")
        if not notice:
            return
        try:
            await event.send(event.chain_result([Plain(str(notice))]))
        except Exception as exc:  # noqa: BLE001 - 提示失败不影响发音频
            logger.warning(f"Failed to send parser notice: {exc}")

    async def send_post(
        self,
        event: AstrMessageEvent,
        post: Post,
    ) -> bool:
        """Send the parsed post according to chat settings and adapter capabilities.

        Args:
            event: Destination chat event.
            post: Source post to deliver.

        Returns:
            Whether at least one message was sent and all sends succeeded.
        """
        await self._send_notice(event, post)
        comment_limit = max(0, self.cfg.collection.max_comments)

        def select_comments(source: Post) -> Post:
            contents = [
                replace(item, post=select_comments(item.post))
                if isinstance(item, PostReferenceContent)
                else item
                for item in source.contents or ()
            ]
            return replace(
                source,
                contents=contents if source.contents is not None else None,
                comments=source.comments[:comment_limit],
            )

        post = select_comments(post)
        contents = list(post.contents or ())
        single_media = self._single_media(contents)
        if isinstance(single_media, GalleryContent) and (
            single_media.background_audio is None
            or isinstance(single_media.items[0], ImageContent)
        ):
            entry = single_media.items[0]
            contents = [entry if item is single_media else item for item in contents]
            single_media = entry
        mode = self.cfg.send.single_media_mode
        if (
            (post.extra or {}).get("audio_only")
            and isinstance(single_media, AudioContent)
        ):
            outcome = await self._send_media_only(event, post, single_media)
            if outcome is not None:
                return outcome
        if mode == "media_only" and single_media is not None:
            outcome = await self._send_media_only(event, post, single_media)
            if outcome is not None:
                return outcome
        full_media_card = mode == "full" and single_media is not None

        transcript_audio = (
            single_media
            if full_media_card and isinstance(single_media, AudioContent)
            else None
        )
        card_text_limit = max(0, int(getattr(self.cfg.send, "card_text_limit", 0) or 0))
        body_text = extract_post_body(post, contents)
        is_long_body = card_text_limit > 0 and len(body_text) > card_text_limit

        if is_long_body:
            # 超过 2000 字：单张预览卡（截断）→ 合并转发完整正文+全部媒体 → 若超 5000 字再单独附发 .md
            _, markdown = await self._prepare_markdown_attachment(
                event, post, contents, transcript_audio
            )
            section_chains, card_chains = await self._prepare_long_text_section(
                event,
                post,
                contents,
                limit=card_text_limit,
            )
            chains = list(section_chains)
            standalone_chains: set[int] = set()
            if markdown is not None:
                md_chain: list[BaseMessageComponent] = [markdown.file]
                chains.append(md_chain)
                standalone_chains.add(id(md_chain))
            novel_zh_file = await self._prepare_pixiv_novel_translation_txt(event, post)
            if novel_zh_file is not None:
                txt_chain: list[BaseMessageComponent] = [novel_zh_file]
                chains.append(txt_chain)
                standalone_chains.add(id(txt_chain))
            if not chains:
                logger.warning("Parser result is empty. Skipping send.")
                raise ParseException("未解析到可发送内容")
            return await self._send_chains(
                event,
                post,
                chains,
                markdown,
                card_chains=card_chains,
                standalone_chains=standalone_chains,
                force_forward=True,
                markdown_fallback_on_failure=False,
            )

        contents, markdown = await self._prepare_markdown_attachment(
            event, post, contents, transcript_audio
        )

        sections = (
            [contents]
            if markdown is not None or full_media_card
            else list(self._sections(contents))
        )
        chains = []
        card_chains = set()
        attached_image_paths: set[Path] | None = (
            set() if self.cfg.send.attach_images else None
        )
        for index, section in enumerate(sections):
            first = index == 0
            last = index == len(sections) - 1
            preview_post = replace(
                post,
                contents=section,
                title=post.title if first else "",
                author=post.author if first else None,
                timestamp=post.timestamp if first else None,
                summary=post.summary if first else "",
                cover=post.cover if first else None,
                view_count=post.view_count if last else None,
                like_count=post.like_count if last else None,
                favorite_count=post.favorite_count if last else None,
                share_count=post.share_count if last else None,
                approximate_counts=post.approximate_counts if last else {},
                comments=post.comments if last else [],
                comment_count=post.comment_count if last else None,
            )
            section_chains, section_cards = await self._prepare_section(
                event,
                preview_post,
                markdown.file if first and markdown is not None else None,
                full_media_card=full_media_card,
                attached_image_paths=attached_image_paths,
            )
            chains.extend(section_chains)
            card_chains.update(section_cards)
        novel_zh_file = await self._prepare_pixiv_novel_translation_txt(event, post)
        if novel_zh_file is not None:
            chains.append([novel_zh_file])
        if not chains:
            logger.warning("Parser result is empty. Skipping send.")
            raise ParseException("未解析到可发送内容")

        return await self._send_chains(
            event, post, chains, markdown, card_chains=card_chains
        )

    async def _prepare_long_text_section(
        self,
        event: AstrMessageEvent,
        post: Post,
        contents: list[Content],
        *,
        limit: int,
    ) -> tuple[list[list[BaseMessageComponent]], set[int]]:
        """Render a single truncated preview card and build 1200-char forwarded chains."""
        card_post = build_truncated_card_post(post, contents, limit)
        card = None
        try:
            translations = {}
            translator = self.service.translator
            if translator.card_enabled:
                try:
                    translations = await translator.translate_post(card_post)
                except Exception:
                    logger.exception("Failed to translate parser preview card")
            if translations:
                card = await self.renderer.render_card_styled(
                    card_post, translations=translations
                )
            else:
                card = await self.renderer.render_card_styled(card_post)
            if card and not card.paths:
                card = None
        except Exception:
            logger.exception("Failed to prepare parser preview card")

        card_chains: list[list[BaseMessageComponent]] = []
        card_chain_ids: set[int] = set()
        if card:
            for path in card.paths:
                event.track_temporary_local_file(str(path))
                raw_png = path.with_suffix(".png")
                if raw_png != path and raw_png.exists():
                    event.track_temporary_local_file(str(raw_png))
                card_chain: list[BaseMessageComponent] = [self._image_from_path(path)]
                card_chains.append(card_chain)
                card_chain_ids.add(id(card_chain))

        forwarded = build_forwarded_contents(post, contents)
        items, attachment_images = await self._prepare_contents(forwarded)
        attachment_images.update(
            id(item) for item in items if isinstance(item, ImageContent)
        )
        segments = await self._build_segments(
            items,
            event=event,
            covered_content_ids=frozenset(),
            covered_images=frozenset(),
            attachment_images=attachment_images,
            post_cover=post.cover.source if post.cover else None,
        )
        forward_chains: list[list[BaseMessageComponent]] = []
        for seg in segments:
            if isinstance(seg, Plain):
                forward_chains.append([seg])
            else:
                forward_chains.extend(self._split_chains([seg]))
        if not card and post.comments:
            forward_chains.append([Plain(format_chat_comments(post))])
        return card_chains + forward_chains, card_chain_ids

    async def _send_chains(
        self,
        event: AstrMessageEvent,
        post: Post,
        chains: list[list[BaseMessageComponent]],
        markdown: _MarkdownAttachment | None = None,
        *,
        card_chains: set[int] | None = None,
        standalone_chains: set[int] | None = None,
        force_forward: bool = False,
        markdown_fallback_on_failure: bool = True,
    ) -> bool:
        card_ids = card_chains or set()
        standalone_ids = standalone_chains or set()
        # Keep parser cards and explicitly standalone attachments outside merged
        # forward batches so cards stay directly visible (and record message_id)
        # and post-forward Markdown files are sent right after the forward.
        ordered: list[list[BaseMessageComponent]] = []
        merge_buffer: list[list[BaseMessageComponent]] = []
        for chain in chains:
            if id(chain) in card_ids or id(chain) in standalone_ids:
                if merge_buffer:
                    ordered.extend(
                        self._merge_chains_if_needed(
                            event,
                            merge_buffer,
                            node_name=post.platform.display_name,
                            force_forward=force_forward,
                        )
                    )
                    merge_buffer = []
                ordered.append(chain)
            else:
                merge_buffer.append(chain)
        if merge_buffer:
            ordered.extend(
                self._merge_chains_if_needed(
                    event,
                    merge_buffer,
                    node_name=post.platform.display_name,
                    force_forward=force_forward,
                )
            )
        pending = deque(ordered)
        all_sent = True
        while pending:
            chain = pending.popleft()
            if id(chain) in card_ids:
                error = await self._send_card(event, chain)
            else:
                error = await self._send_chain(event, chain)
            if (
                error is not None
                and len(chain) == 1
                and isinstance(batch := chain[0], Nodes)
                and batch.nodes
            ):
                logger.warning("合并转发发送失败，改为逐条发送: %s", error)
                pending.extendleft(node.content for node in reversed(batch.nodes))
                continue
            sent = error is None
            if (
                not sent
                and markdown_fallback_on_failure
                and markdown is not None
                and chain == [markdown.file]
            ):
                sent = True
                fallback = format_post_markdown(
                    markdown.post, include_media_links=False
                )
                for chunk in re.findall(r"[\s\S]{1,1800}", fallback):
                    sent = (
                        await self._send_chain(event, [Plain(chunk)]) is None and sent
                    )
            all_sent = sent and all_sent
        return all_sent

    def _card_post(
        self,
        post: Post,
        single_media: MediaContent | GalleryContent | None,
        *,
        link_list: bool,
        has_markdown: bool,
        full_media_card: bool,
    ) -> Post | None:
        single_image = single_media if isinstance(single_media, ImageContent) else None
        card_contents = [] if link_list else post.contents or []
        if has_markdown or full_media_card:
            media = (
                single_media.items[0]
                if isinstance(single_media, GalleryContent)
                else single_media
            )
            cover = post.cover
            prefix: list[Content] = []
            if post.summary and post.summary != post.title:
                prefix.append(TextContent(post.summary))
            if cover is not None and cover.source is not self._preview_source(media):
                prefix.append(cover)
            if has_markdown:
                prefix.append(TextContent("完整正文见 Markdown 附件"))
                card_contents = [
                    item
                    for item in card_contents
                    if not isinstance(item, ImageContent) or item is single_image
                ]
            return replace(post, contents=prefix + card_contents)

        simple_attachment = (
            isinstance(single_media, FileContent)
            and not single_media.description
            or isinstance(single_media, AudioContent)
            and not (
                single_media.cover
                or single_media.description
                or single_media.transcript
            )
        )
        standalone = single_media if simple_attachment or single_image else None
        metadata = (
            (standalone is None and post.title)
            or post.author
            or post.timestamp is not None
            or post.comments
            or post.summary
            or post.cover
            or any(
                count is not None
                for count in (
                    post.view_count,
                    post.like_count,
                    post.favorite_count,
                    post.share_count,
                )
            )
            or interaction_count_labels(post.approximate_counts)
        )
        body = [item for item in card_contents if item is not standalone]
        simple = not body or (
            len(body) == 1
            and isinstance(body[0], TextContent)
            and "\n" not in body[0].text.strip()
        )
        if metadata or not simple:
            return replace(post, contents=card_contents)
        return None

    async def _prepare_section(
        self,
        event: AstrMessageEvent,
        post: Post,
        markdown_file: File | None,
        *,
        full_media_card: bool,
        attached_image_paths: set[Path] | None,
    ) -> tuple[list[list[BaseMessageComponent]], set[int]]:
        contents = post.contents or []
        link_list = len(contents) > 1 and all(
            isinstance(item, LinkContent) for item in contents
        )
        single_media = self._single_media(contents)
        single_image = single_media if isinstance(single_media, ImageContent) else None
        card_post = self._card_post(
            post,
            single_media,
            link_list=link_list,
            has_markdown=markdown_file is not None,
            full_media_card=full_media_card,
        )
        card = None
        if card_post is not None:
            try:
                translations = {}
                translator = self.service.translator
                if translator.card_enabled:
                    try:
                        translations = await translator.translate_post(card_post)
                    except Exception:
                        logger.exception("Failed to translate parser preview card")
                if translations:
                    card = await self.renderer.render_card_styled(
                        card_post, translations=translations
                    )
                else:
                    card = await self.renderer.render_card_styled(card_post)
                if card and not card.paths:
                    card = None
            except Exception:
                logger.exception("Failed to prepare parser preview card")

        card_chains: list[list[BaseMessageComponent]] = []
        card_chain_ids: set[int] = set()
        prefix: list[BaseMessageComponent] = []
        tail: list[list[BaseMessageComponent]] = []
        if card:
            for path in card.paths:
                event.track_temporary_local_file(str(path))
                raw_png = path.with_suffix(".png")
                if raw_png != path and raw_png.exists():
                    event.track_temporary_local_file(str(raw_png))
                card_chain: list[BaseMessageComponent] = [self._image_from_path(path)]
                card_chains.append(card_chain)
                card_chain_ids.add(id(card_chain))
        ids = card.content_ids if card else frozenset()
        delivery = list(iter_chat_contents(post, describe_reference=not card))
        if link_list:
            delivery = [
                replace(item, description="", preview=None)
                for item in delivery
                if isinstance(item, LinkContent)
            ]
        items, attachment_images = await self._prepare_contents(delivery)
        if card and attached_image_paths is not None:
            attachment_images.update(
                id(item)
                for item in items
                if isinstance(item, ImageContent) and item.source in card.images
            )
        if markdown_file is not None:
            attachment_images.update(
                id(item) for item in contents if isinstance(item, ImageContent)
            )
        elif single_image is not None:
            attachment_images.add(id(single_image))
        if not card and not items and post.cover is not None:
            items.append(post.cover)
        segments = await self._build_segments(
            [
                item
                for item in items
                if id(item) not in ids
                or isinstance(item, (MediaContent, LinkContent, LiveRoomContent))
            ],
            event=event,
            covered_content_ids=ids,
            covered_images=card.images if card else frozenset(),
            attachment_images=attachment_images,
            attached_image_paths=attached_image_paths,
            post_cover=post.cover.source if post.cover else None,
            style_image=card is None and card_post is None and single_image is not None,
        )
        if not card and (
            card_post is not None
            or single_image is None
            or not any(isinstance(segment, Image) for segment in segments)
        ):
            text = "\n".join(
                filter(
                    None,
                    (post.title, post.author.name if post.author else "", post.summary),
                )
            )
            if text and not any(
                isinstance(item, TextContent) and item.text == text for item in contents
            ):
                prefix.append(Plain(f"{text}\n"))
        if not card and post.comments:
            text = format_chat_comments(post)
            if (
                markdown_file is None
                and prefix + segments
                and all(isinstance(segment, Plain) for segment in prefix + segments)
            ):
                segments.append(Plain(f"\n\n{text}"))
            else:
                tail.append([Plain(text)])

        if markdown_file is not None:
            return (
                card_chains
                + self._split_chains(prefix)
                + [[markdown_file]]
                + self._split_chains(segments)
                + tail,
                card_chain_ids,
            )
        return card_chains + self._split_chains(prefix + segments) + tail, card_chain_ids
