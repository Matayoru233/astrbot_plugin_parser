import re
from asyncio import to_thread
from contextlib import aclosing
from functools import partial

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star
from astrbot.core import AstrBotConfig
from astrbot.core.message.components import At, Image, Json, Plain, Reply
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)
from astrbot.core.star.filter.command import GreedyStr

from .core.config import PluginConfig
from .core.exception import ParseException
from .core.models import LoginStatus, Post
from .core.parsers import QQChannelParser
from .core.quality_prompt import QualityChoice, QualityPromptManager
from .core.renderer import PostCardRenderer, SearchCandidateRenderer
from .core.sender import MessageSender
from .core.service import ParserService
from .core.utils.arbiter import ArbiterContext, EmojiLikeArbiter
from .core.utils.selection import SearchSelection, SearchSelectionManager
from .core.utils.share import (
    QQShareCard,
    extract_json_url,
    extract_qq_card_url,
    extract_qq_share_card,
    extract_qqchannel_card,
    normalize_card_title,
    search_title_keywords,
)
from .core.utils.time import format_duration
from .core.web_controller import WebController

SEARCH_COMMANDS = {
    "B站搜索": "bilibili",
    "抖音搜索": "douyin",
    "A站搜索": "acfun",
    "快手搜索": "kuaishou",
    "微博搜索": "weibo",
    "Pixiv搜索": "pixiv",
    "老福特搜索": "lofter",
    "CPP搜索": "allcpp",
    "腾讯频道搜索": "qqchannel",
    "NGA搜索": "nga",
    "米游社搜索": "miyoushe",
    "虎扑搜索": "hupu",
    "贴吧搜索": "tieba",
    "CSDN搜索": "csdn",
    "豆瓣搜索": "douban",
    "GitHub搜索": "github",
    "Github搜索": "github",
    "Gitee搜索": "gitee",
    "GitLab搜索": "gitlab",
    "Gitlab搜索": "gitlab",
    "Steam搜索": "steam",
    "TapTap搜索": "taptap",
    "YouTube搜索": "youtube",
    "V2EX搜索": "v2ex",
    "今日头条搜索": "toutiao",
}
SEARCH_PLATFORM_BY_COMMAND = {
    alias: platform_name
    for command, platform_name in SEARCH_COMMANDS.items()
    for alias in (command, command.lower())
}


class ParserPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config, context=context)
        self.service = ParserService(self.cfg)
        self.card_renderer = PostCardRenderer(self.cfg, self.service)
        self.sender = MessageSender(self.cfg, self.service, self.card_renderer)
        self.search_renderer = SearchCandidateRenderer(self.cfg)
        self.search_selections = SearchSelectionManager(
            self.sender.recall_search_candidates
        )
        self.quality_prompts = QualityPromptManager(
            timeout=float(self.cfg.send.quality_prompt_timeout or 30)
        )
        self.arbiter = EmojiLikeArbiter()
        self.web_controller = WebController(context, self.cfg, self.service)

    async def initialize(self) -> None:
        """Start the parser service when AstrBot loads the plugin."""
        await to_thread(self.sender.renderer.load_resources)
        await self.service.initialize()
        registry = getattr(self.context, "service", None)
        if registry is not None:
            from .core.public_api import MediaParserImpl
            from .service_protocol import MediaParser

            registry.provide((MediaParser, MediaParserImpl(self.service)))

    async def terminate(self) -> None:
        """Stop the parser service when AstrBot unloads the plugin."""
        await self.web_controller.close()
        await self.quality_prompts.cancel_all()
        await self.service.terminate()

    async def _send_or_prompt(self, event: AstrMessageEvent, post: Post) -> bool:
        """Send a parsed post, or ask for the audio quality first."""
        prompt = (post.extra or {}).get("quality_prompt")
        if prompt:
            return await self._ask_quality(event, event.unified_msg_origin, prompt)
        if await self.sender.send_post(event, post):
            return True
        logger.warning("[parser] Sending parsed post failed")
        await self._send_error_notice(event, "发送失败，请稍后再试")
        return False

    async def _ask_quality(
        self, event: AstrMessageEvent, umo: str, prompt: dict
    ) -> bool:
        """Send the quality menu and hold this parse until the user picks one."""
        options: list[tuple[str, str]] = prompt["options"]
        default: str = prompt["default"]
        default_label = dict(options).get(default, options[0][1])
        wait = int(self.quality_prompts.timeout)
        lines = [
            f"🎵 {prompt['title']}",
            f"请选择音质（{wait} 秒内回复数字或关键词）：",
        ]
        lines.extend(
            f"{index}. {label}" for index, (_, label) in enumerate(options, 1)
        )
        lines.append(f"不回复将按默认「{default_label}」发送")
        try:
            await event.send(event.chain_result([Plain("\n".join(lines))]))
        except Exception as exc:  # noqa: BLE001 - 发不出提示就别挂起
            logger.warning(f"[音质选择] 发送选择提示失败: {exc}")
            await self._send_error_notice(
                event, "解析失败：发送音质选择提示失败，请稍后再试"
            )
            return False
        self.quality_prompts.register(
            QualityChoice(
                umo=umo,
                sender_id=str(event.get_sender_id()),
                title=prompt["title"],
                options=options,
                default=default,
                rebuild=prompt["rebuild"],
                event=event,
                send=self.sender.send_post,
                finalize=prompt.get("finalize"),
            )
        )
        return True

    async def _handle_quality_reply(
        self, event: AstrMessageEvent, umo: str
    ) -> bool:
        """Handle a quality choice reply; True means the message was consumed."""
        prompts = getattr(self, "quality_prompts", None)
        if prompts is None:
            return False
        sender_id = str(event.get_sender_id())
        if not prompts.get(umo, sender_id):
            return False
        quality = prompts.match_reply(umo, sender_id, event.message_str)
        if not quality:
            # Not a choice: let the message through and keep the timeout fallback.
            return False
        choice = prompts.get(umo, sender_id)
        try:
            post = await prompts.choose(umo, sender_id, quality)
        except Exception as exc:  # noqa: BLE001 - 回复错误不应中断消息流
            logger.warning(f"[音质选择] 按 {quality} 重新解析失败: {exc}")
            if choice is not None:
                await prompts._finalize(choice, False)
            await self._send_error_notice(event, self._failure_text(exc))
            return True
        if post is None:
            if choice is not None:
                await prompts._finalize(choice, False)
            return False
        sent = await self.sender.send_post(event, post)
        if choice is not None:
            await prompts._finalize(choice, sent)
        if sent:
            return True
        logger.warning("[音质选择] 发送所选音质结果失败")
        await self._send_error_notice(event, "发送失败，请稍后再试")
        return True

    async def _compete(self, event: AiocqhttpMessageEvent) -> bool:
        """Run OneBot arbitration for a message with a supported link"""
        raw = event.message_obj.raw_message
        if not isinstance(raw, dict):
            logger.warning(f"Unexpected raw_message type: {type(raw)}")
            return False
        return await self.arbiter.compete(
            bot=event.bot,
            ctx=ArbiterContext(
                message_id=int(raw["message_id"]),
                msg_time=int(raw["time"]),
                self_id=int(raw["self_id"]),
            ),
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("开启解析")
    async def open_parser(self, event: AstrMessageEvent):
        """开启当前会话的解析"""
        session_id = event.unified_msg_origin
        self.cfg.remove_blacklist(session_id)
        whitelist = self.cfg.rules.whitelist
        if whitelist and session_id not in whitelist:
            yield event.plain_result("当前会话不在解析白名单内，仍无法触发自动解析")
            return
        yield event.plain_result("已开启，发送链接即可触发解析")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("关闭解析")
    async def close_parser(self, event: AstrMessageEvent):
        """关闭当前会话的解析"""
        self.cfg.add_blacklist(event.unified_msg_origin)
        yield event.plain_result("已关闭，本会话不再触发链接解析")

    @filter.command("找片", alias=set(SEARCH_PLATFORM_BY_COMMAND))
    async def search_items(self, event: AstrMessageEvent, search_term: GreedyStr):
        """找片 <搜索词>，也可用 B站搜索、抖音搜索..."""
        if not search_term:
            yield event.plain_result("请输入搜索关键词")
            return
        command = event.get_message_str().split(maxsplit=1)[0]
        platform_name = SEARCH_PLATFORM_BY_COMMAND.get(command, "")
        platform_names = {
            platform.name for platform in self.service.searchable_platforms()
        }
        if platform_name and platform_name not in platform_names:
            yield event.plain_result("该平台未启用搜索")
            return
        if not platform_names:
            yield event.plain_result("当前没有启用的视频搜索平台")
            return

        async with self.search_selections.open(event) as selection:
            if selection.replaced:
                return
            count = self.cfg.collection.search_count
            results = await self.service.search_with_fallback(
                search_term,
                platform_name=platform_name,
                count=count,
            )
            if selection.replaced:
                return
            results = results[:count]
            if not results:
                yield event.plain_result("搜索失败或没有找到相关内容")
                await selection.recall()
                return

            platform_name = platform_name or results[0].platform.name
            displayed_page = 1

            async def turn_page(reply: AstrMessageEvent, page: int) -> None:
                nonlocal displayed_page
                if displayed_page == page:
                    return
                try:
                    next_results = await self.service.search(
                        platform_name, search_term, page=page, count=count
                    )
                except Exception:
                    logger.exception("Failed to load parser search page %s", page)
                    if not selection.replaced:
                        await reply.send(
                            reply.plain_result("这一页加载失败，可以再试一次")
                        )
                    return
                if selection.replaced:
                    return
                if not next_results:
                    await reply.send(reply.plain_result(f"第 {page} 页没有搜索结果"))
                    return
                fallback = await self._show_search_page(
                    selection, reply, next_results[:count], page, keyword=search_term
                )
                if not selection.replaced:
                    displayed_page = page
                    if fallback is not None:
                        await reply.send(reply.plain_result(fallback))
                        await selection.recall()

            fallback = await self._show_search_page(
                selection, event, results, 1, keyword=search_term
            )
            if selection.replaced:
                return
            if fallback is not None:
                yield event.plain_result(fallback)
                await selection.recall()
            await self.search_selections.wait(
                selection,
                partial(self._deliver_search_result, selection),
                turn_page=turn_page,
            )
            event.stop_event()

    async def _show_search_page(
        self,
        selection: SearchSelection,
        event: AstrMessageEvent,
        results: list[Post],
        page: int,
        *,
        keyword: str,
    ) -> str | None:
        candidates = dict(enumerate(results, 1))
        try:
            sources = list(
                dict.fromkeys(
                    source
                    for result in results
                    for source in (
                        result.cover.source if result.cover else None,
                        result.author.avatar
                        if result.author and result.author.name
                        else None,
                    )
                    if source is not None
                )
            )
            async with aclosing(
                self.service.load_media(
                    sources=sources, timeout=self.cfg.network.common_timeout
                )
            ) as updates:
                thumbnails = {
                    update.source: update.path
                    async for update in updates
                    if update.path is not None
                }
            if selection.replaced:
                return None
            image = await self.search_renderer.render(
                candidates, thumbnails=thumbnails, keyword=keyword
            )
            if selection.replaced:
                return None
            message_id = await self.sender.send_search_candidates(event, image)
        except Exception:
            logger.exception("Failed to display parser search candidates")
            if selection.replaced:
                return None
            selection.candidates = candidates
            return self.search_renderer.render_text(candidates, page=page)
        await selection.replace_menu(message_id)
        selection.candidates = candidates
        return None

    async def _deliver_search_result(
        self, selection: SearchSelection, event: AstrMessageEvent, candidate: Post
    ) -> bool:
        try:
            post = await self.service.parse_search_result(candidate)
            if selection.replaced:
                return False
            if await self.sender.send_post(event, post):
                return True
            await self._send_error_notice(event, "发送失败，请稍后再试")
            return False
        except Exception as exc:
            logger.warning("Failed to deliver selected search item: %s", exc)
            if not selection.replaced:
                await self._send_error_notice(
                    event, self._failure_text(exc, "所选内容解析失败")
                )
            return False

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("扫码登录")
    async def login(self, event: AstrMessageEvent, search_term: GreedyStr):
        """扫码登录 <平台搜索词>"""
        matches = self.service.find_login_platforms(search_term.strip() or "bili")
        if len(matches) != 1:
            candidates = matches or self.service.find_login_platforms()
            options = "、".join(
                f"{platform.display_name}（{platform.name}）" for platform in candidates
            )
            if not candidates:
                message = "当前没有已启用且支持登录的解析平台"
            elif matches:
                message = f"匹配到多个平台，请缩小搜索范围：{options}"
            else:
                message = f"未匹配到可登录的平台。可登录平台：{options}"
            yield event.plain_result(message)
            return

        status_messages = {
            LoginStatus.SCANNED: "二维码已扫描，请确认登录",
            LoginStatus.SUCCESS: "登录成功",
            LoginStatus.EXPIRED: "二维码过期，请重新生成",
            LoginStatus.TIMEOUT: "二维码登录超时，请重新生成",
            LoginStatus.FAILED: "登录失败，请重新发起登录",
            LoginStatus.CREDENTIALS_REJECTED: "已确认扫码，但平台未接受这次登录的凭证",
            LoginStatus.VERIFICATION_REQUIRED: "平台要求额外验证，请在官方应用或网页完成验证后重新登录",
            LoginStatus.BROWSER_COOKIE_REQUIRED: "平台要求官网浏览器签发的标识。请在插件设置中补充 Cookie 后重试",
            LoginStatus.SAVE_FAILED: "平台已确认登录，但保存凭据失败",
            LoginStatus.BUSY: "此平台已有登录流程",
        }
        async with aclosing(self.service.login(matches[0].name)) as updates:
            async for update in updates:
                if update.status == LoginStatus.QR_READY and update.qr_code is not None:
                    yield event.chain_result([Image.fromBytes(update.qr_code)])
                elif message := status_messages.get(update.status):
                    yield event.plain_result(message)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent) -> None:
        """监听消息，检测链接"""
        session_id = event.unified_msg_origin
        rules = self.cfg.rules
        if (rules.whitelist and session_id not in rules.whitelist) or (
            session_id in rules.blacklist
        ):
            return
        try:
            if await self._handle_quality_reply(event, session_id):
                return
        except Exception as exc:
            await self._notify_parse_failure(event, exc)
            return

        chain = event.get_messages()
        if not chain:
            return

        text = event.message_str
        self_id = event.get_self_id()
        mentioned_ids: set[str] = set()
        for seg in chain:
            if isinstance(seg, At):
                mentioned_ids.add(str(seg.qq))
            elif isinstance(seg, Plain):
                mentioned_ids.update(re.findall(r"<@!?([^>\s]+)>", seg.text))
        if (
            rules.require_at_in_group
            and event.get_message_type() == MessageType.GROUP_MESSAGE
            and self_id not in mentioned_ids
            and "qq_official" not in mentioned_ids
        ):
            return
        if (
            mentioned_ids
            and self_id not in mentioned_ids
            and "qq_official" not in mentioned_ids
        ):
            return

        is_qq_official = isinstance(event, QQOfficialMessageEvent)
        raw_data = None
        if is_qq_official:
            raw_data = getattr(event.message_obj.raw_message, "raw_data", None)
        channel_card = None
        search_card = None
        for seg in chain:
            if isinstance(seg, Json):
                channel_card = extract_qqchannel_card(seg.data)
                if (
                    url := channel_card.url
                    if channel_card
                    else extract_json_url(seg.data)
                ):
                    text = url
                    break
        else:
            if is_qq_official:
                channel_card = extract_qqchannel_card(raw_data)
                if channel_card:
                    text = channel_card.url
                else:
                    card_url = extract_qq_card_url(text, raw_data)
                    if card_url:
                        text = card_url
                    else:
                        search_card = extract_qq_share_card(text, raw_data)

        reply_seg = next((seg for seg in chain if isinstance(seg, Reply)), None)
        if rules.enable_reply_parse and reply_seg:
            reply_texts = []
            reply_card = None
            reply_search_card = None
            for seg in reply_seg.chain or []:
                if isinstance(seg, Plain):
                    reply_texts.append(seg.text)
                elif isinstance(seg, Json):
                    card = extract_qqchannel_card(seg.data)
                    reply_card = reply_card or card
                    url = card.url if card else extract_json_url(seg.data)
                    reply_texts.append(url)
                    if not url:
                        reply_search_card = reply_search_card or extract_qq_share_card(
                            "", {"ark_data": seg.data}
                        )
            reply_text = "".join(value for value in reply_texts if value)
            if is_qq_official:
                quoted_data = None
                if (
                    isinstance(raw_data, dict)
                    and str(raw_data.get("message_type")) == "103"
                ):
                    elements = raw_data.get("msg_elements")
                    if isinstance(elements, list) and elements:
                        quoted_data = elements[0]
                reply_card = reply_card or extract_qqchannel_card(quoted_data)
                if reply_card:
                    reply_text = reply_card.url
                else:
                    quoted_url = extract_qq_card_url(reply_text, quoted_data)
                    if quoted_url:
                        reply_text = quoted_url
                    else:
                        reply_search_card = reply_search_card or extract_qq_share_card(
                            reply_text, quoted_data
                        )
            if reply_text or reply_card or reply_search_card:
                text = reply_text
                channel_card = reply_card
                search_card = reply_search_card

        before_parse = (
            partial(self._compete, event)
            if isinstance(event, AiocqhttpMessageEvent) and not event.is_private_chat()
            else None
        )
        preferred = None
        if channel_card is not None and isinstance(
            channel := self.service.get_parser("qqchannel"), QQChannelParser
        ):
            preferred = (channel_card.url, partial(channel.parse_card, channel_card))
        fallback = None
        if search_card is not None:
            enabled = getattr(rules, "search_card_fallback", None)
            if enabled is None or enabled:
                target = normalize_card_title(search_card.title)
                fallback = (
                    f"search:{search_card.platform}:{target}",
                    partial(self._parse_share_card, search_card, target),
                )
        try:
            await self.service.parse_message(
                text,
                session_id,
                before_parse=before_parse,
                preferred=preferred,
                fallback=fallback,
                send_post=partial(self._send_or_prompt, event),
            )
        except Exception as exc:
            await self._notify_parse_failure(event, exc)

    @staticmethod
    def _failure_text(exc: Exception | None, prefix: str = "解析失败") -> str:
        detail = (
            getattr(exc, "message", None)
            if isinstance(exc, ParseException)
            else None
        )
        detail = detail.strip() if isinstance(detail, str) else ""
        return f"{prefix}：{detail or '请稍后再试'}"

    async def _send_error_notice(self, event: AstrMessageEvent, text: str) -> None:
        is_stopped = getattr(event, "is_stopped", None)
        if callable(is_stopped) and is_stopped():
            return
        try:
            await event.send(event.plain_result(text))
        except Exception as send_exc:
            logger.warning(
                "[parser] Failed to report error (%s): %s",
                type(send_exc).__name__,
                send_exc,
            )

    async def _notify_parse_failure(
        self, event: AstrMessageEvent, exc: Exception
    ) -> None:
        logger.warning(
            "[parser] Failed to handle message (%s): %s", type(exc).__name__, exc
        )
        await self._send_error_notice(event, self._failure_text(exc))

    async def _parse_share_card(self, card: QQShareCard, target: str) -> Post:
        """Resolve a title-only QQ share card using an exact title match.

        Raises:
            ParseException: The card cannot be resolved; the message is shown to
                the user so a failed share-card parse never ends silently.
        """
        parser = self.service.get_parser(card.platform)
        if parser is None:
            raise ParseException("暂不支持解析该分享卡片，请发送原链接")
        if not parser.supports_search or not target:
            raise ParseException("无法识别分享卡片内容，请发送原链接")
        search_failed = False
        matched = False
        last_error: Exception | None = None
        for keyword in search_title_keywords(card.title):
            try:
                results = await self.service.search(
                    card.platform, keyword, count=self.cfg.collection.search_count
                )
            except Exception as exc:
                search_failed = True
                logger.warning(
                    "[parser] Share card title search failed for %s (%r): %s",
                    card.platform,
                    keyword,
                    exc,
                )
                continue
            matches = [
                result
                for result in results
                if result.url and normalize_card_title(result.title) == target
            ]
            if not matches:
                continue
            matched = True
            for result in matches:
                try:
                    parsed = await self.service.parse_search_result(result)
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        "[parser] Share card candidate parse failed for %s: %s",
                        result.url,
                        exc,
                    )
                    continue
                if parsed is not None:
                    return parsed
            break
        if matched or last_error is not None:
            detail = (
                last_error.message
                if isinstance(last_error, ParseException)
                else ""
            )
            raise ParseException(detail or "分享卡片解析失败，请稍后再试")
        if search_failed:
            raise ParseException("分享卡片搜索失败，请稍后再试")
        logger.info(
            "[parser] No exact title match for %s share card: %s",
            card.platform,
            card.title,
        )
        raise ParseException("未找到该分享卡片对应的内容")

    @filter.llm_tool(name="search_media")
    async def llm_search_media(
        self,
        event: AstrMessageEvent,
        keyword: str,
        platform: str = "",
    ) -> str:
        """Search supported platforms and return media candidates with parseable URLs.

        Args:
            keyword(string): Search phrase for the media. For LOFTER, use a tag.
            platform(string): Optional platform ID or display name, matched
                case-insensitively. Supported IDs are acfun, allcpp, bilibili,
                csdn, douban, douyin, gitee, github, gitlab, hupu, kuaishou,
                lofter, miyoushe, nga, pixiv, qqchannel, steam, taptap, tieba,
                toutiao, v2ex, weibo, and youtube.
                Only enabled platforms can be searched. When omitted, searches
                enabled platforms in configured order and returns the first
                non-empty batch.

        Returns:
            Numbered media candidates with URLs that can be passed to
            parse_media_url.
        """
        keyword = keyword.strip()
        if not keyword:
            return "Please provide a search keyword."

        platforms = self.service.searchable_platforms()
        requested_platform = platform.strip().casefold()
        platform_name = ""
        if requested_platform:
            selected_platform = next(
                (
                    item
                    for item in platforms
                    if requested_platform
                    in (item.name.casefold(), item.display_name.casefold())
                ),
                None,
            )
            if selected_platform is None:
                options = ", ".join(
                    f"{item.display_name} ({item.name})" for item in platforms
                )
                return f"Unsupported search platform. Available platforms: {options or 'none'}"
            platform_name = selected_platform.name

        try:
            results = await self.service.search_with_fallback(
                keyword,
                platform_name=platform_name,
                count=self.cfg.collection.search_count,
            )
        except Exception:
            logger.exception("Media search failed")
            return "Media search failed."

        if not results:
            return "No matching media found."

        lines = [
            f"Search platform: {results[0].platform.display_name}",
            "Choose the candidate that best matches the user's request, then call parse_media_url with its URL to send the parsed media.",
        ]
        for index, result in enumerate(results, start=1):
            details = [result.title]
            if result.author and result.author.name:
                details.append(f"Author: {result.author.name}")
            if duration := format_duration(result.duration):
                details.append(f"Duration: {duration}")
            if (result.view_count or 0) > 0:
                details.append(f"Views: {result.view_count}")
            if result.summary:
                details.append(result.summary)
            details.append(f"URL: {result.url}")
            lines.append(f"{index}. " + "\n   ".join(details))
        return "\n".join(lines)

    @filter.llm_tool(name="parse_media_url")
    async def llm_parse_media_url(self, event: AstrMessageEvent, url: str) -> str:
        """Parse and send media from a video, image collection, or audio URL.

        Args:
            url(string): URL of the media to parse.

        Returns:
            A status message describing the parse and send result.
        """
        try:
            post = await self.service.parse_url(url)
            prompt = (post.extra or {}).get("quality_prompt")
            if prompt:
                post = await prompt["rebuild"](prompt["default"])
            sent = await self.sender.send_post(event, post)
            if not sent:
                return "Media parsing completed, but sending failed."
            return "Media parsed and sent successfully."
        except Exception as exc:
            logger.error("[LLM Tool] Failed to parse URL %s: %s", url, exc)
            return f"Failed to parse media URL: {exc}"
