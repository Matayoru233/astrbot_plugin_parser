import re
from contextlib import aclosing
from dataclasses import replace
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
from astrbot.core.utils.session_waiter import SessionController, session_waiter

from .core.config import PluginConfig
from .core.models import LoginStatus, ParseResult
from .core.quality_prompt import QualityChoice, QualityPromptManager
from .core.renderer import SearchCandidateRenderer
from .core.sender import MessageSender
from .core.service import ParserService
from .core.utils.arbiter import ArbiterContext, EmojiLikeArbiter
from .core.utils.selection import SearchSelectionFilter
from .core.utils.share import (
    extract_json_url,
    extract_qq_card_url,
    extract_qq_share_card,
    extract_qqchannel_card,
)
from .core.web_controller import WebController


class ParserPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config, context=context)
        self.service = ParserService(self.cfg)
        self.sender = MessageSender(self.cfg, self.service)
        self.search_renderer = SearchCandidateRenderer(self.cfg)
        self.quality_prompts = QualityPromptManager(
            timeout=float(self.cfg.send.quality_prompt_timeout or 30)
        )
        self.arbiter = EmojiLikeArbiter()
        self.web_controller = WebController(context, self.cfg, self.service)

    async def initialize(self) -> None:
        """Start the parser service when AstrBot loads the plugin."""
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

    async def _send_or_prompt(
        self, event: AstrMessageEvent, result: ParseResult
    ) -> bool:
        """Send a parsed result, or ask for the audio quality first."""
        prompt = (result.extra or {}).get("quality_prompt")
        if prompt:
            await self._ask_quality(event, event.unified_msg_origin, prompt)
            return True
        return await self.sender.send_parse_result(event, result)

    async def _ask_quality(
        self, event: AstrMessageEvent, umo: str, prompt: dict
    ) -> None:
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
            return
        self.quality_prompts.register(
            QualityChoice(
                umo=umo,
                sender_id=str(event.get_sender_id()),
                title=prompt["title"],
                options=options,
                default=default,
                rebuild=prompt["rebuild"],
                event=event,
                send=self.sender.send_parse_result,
            )
        )

    async def _handle_quality_reply(
        self, event: AstrMessageEvent, umo: str
    ) -> bool:
        """Handle a quality choice reply; True means the message was consumed."""
        sender_id = str(event.get_sender_id())
        if not self.quality_prompts.get(umo, sender_id):
            return False
        quality = self.quality_prompts.match_reply(
            umo, sender_id, event.message_str
        )
        if not quality:
            # Not a choice: let the message through and keep the timeout fallback.
            return False
        try:
            result = await self.quality_prompts.choose(umo, sender_id, quality)
        except Exception as exc:  # noqa: BLE001 - 回复错误不应中断消息流
            logger.warning(f"[音质选择] 按 {quality} 重新解析失败: {exc}")
            await event.send(
                event.plain_result(f"解析失败：{exc}")
            )
            return True
        if result is None:
            return False
        await self.sender.send_parse_result(event, result)
        return True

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

    @filter.command("找片")
    async def search_items(self, event: AstrMessageEvent):
        """找片 <搜索词>，也可用 B站找片、抖音找片、A站找片..."""
        # 此处仅用于显式注册命令
        pass

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_search_command(self, event: AstrMessageEvent):
        """监听 XX找片 命令，并对候选列表进行选择"""
        if not event.is_at_or_wake_command:
            return
        initial_command = event.message_str.partition(" ")[0].casefold()
        platforms = self.service.searchable_platforms()
        platform_routes = {
            f"{platform.display_name}找片".casefold(): platform
            for platform in platforms
        }
        if initial_command != "找片" and initial_command not in platform_routes:
            return
        selection_id, selection_filter = await self.sender.search_selections.begin(
            event
        )
        while self.sender.search_selections.is_current(event, selection_id):
            if not event.is_at_or_wake_command:
                return
            command, _, search_term = event.message_str.partition(" ")
            command = command.casefold()
            search_term = search_term.strip()
            if not command.endswith("找片"):
                return

            if command == "找片":
                selected_platforms = platforms
                is_generic_search = True
            elif command in platform_routes:
                selected_platforms = [platform_routes[command]]
                is_generic_search = False
            else:
                return

            if not search_term:
                yield event.plain_result("请输入搜索关键词")
                await self.sender.search_selections.clear(event, selection_id)
                return
            if not selected_platforms:
                yield event.plain_result("当前没有启用的视频搜索平台")
                await self.sender.search_selections.clear(event, selection_id)
                return

            batch = await self.service.search_batch(
                search_term,
                platform_name="" if is_generic_search else selected_platforms[0].name,
                count=self.cfg.search.result_limit,
            )

            if not self.sender.search_selections.is_current(event, selection_id):
                return
            results = batch.results
            if not results:
                attempted = ", ".join(batch.attempted_platforms) or "none"
                yield event.plain_result(
                    f"搜索失败或没有找到相关内容，已尝试平台：{attempted}"
                )
                await self.sender.search_selections.clear(event, selection_id)
                return

            if is_generic_search:
                platform_names = {
                    platform.name: platform.display_name
                    for platform in self.service.searchable_platforms()
                }
                results = [
                    replace(
                        result,
                        author=(
                            f"{platform_names.get(result.platform, result.platform)} · {result.author}"
                            if result.author
                            else platform_names.get(result.platform, result.platform)
                        ),
                    )
                    for result in results
                ]

            try:
                image = await self.search_renderer.render(
                    results, thumbnail_loader=self.service.search_thumbnail
                )
                if not self.sender.search_selections.is_current(event, selection_id):
                    return
                message_id = await self.sender.send_search_candidates(event, image)
                self.sender.search_selections.set_message(
                    event, selection_id, message_id
                )
            except Exception:
                logger.exception("Failed to render parser search candidates")
                lines = ["搜索结果"]
                lines.extend(
                    f"{index}. {item.title}\n   {item.author} {item.subtitle}".rstrip()
                    for index, item in enumerate(results, start=1)
                )
                yield event.plain_result("\n".join(lines))

            replacement = await self._wait_for_search_selection(
                event, selection_id, selection_filter, results, command
            )
            event.stop_event()
            if replacement is not None:
                await self.sender.search_selections.clear(
                    event, selection_id, recall=True
                )
            else:
                await self.sender.search_selections.cancel_pending(event, selection_id)
            if replacement is None:
                return
            event = replacement
            selection_id, selection_filter = await self.sender.search_selections.begin(
                event
            )

    async def _wait_for_search_selection(
        self,
        event: AstrMessageEvent,
        selection_id: str,
        selection_filter: SearchSelectionFilter,
        results,
        command: str,
    ) -> AstrMessageEvent | None:
        """Wait for a candidate number or return a replacement search request.

        Args:
            event: The event that sent the candidate menu.
            selection_id: ID of the active menu.
            selection_filter: Filter restricting replies to its requester.
            results: Candidates in the order shown to the user.
            command: Command used for the current search.

        Returns:
            A new search command event, or None when selection ends.
        """
        replacement = None

        @session_waiter(timeout=self.cfg.search.timeout)
        async def wait_selection(
            controller: SessionController,
            selection_event: AstrMessageEvent,
        ) -> None:
            nonlocal replacement
            if not self.sender.search_selections.is_current(event, selection_id):
                controller.stop()
                return

            next_command, separator, _ = selection_event.message_str.partition(" ")
            available_search_commands = {
                f"{platform.display_name}找片".casefold()
                for platform in self.service.searchable_platforms()
            }
            if separator and (
                next_command.casefold() == "找片"
                or next_command.casefold() in available_search_commands
            ):
                replacement = selection_event
                controller.stop()
                return

            value = selection_event.message_str.strip()
            if not value.isdigit():
                return
            index = int(value) - 1
            if not 0 <= index < len(results):
                return
            if not self.sender.search_selections.claim(event, selection_id):
                controller.stop()
                return
            controller.stop()
            try:
                result = await self.service.parse_url(results[index].url)
                if not self.sender.search_selections.is_current(event, selection_id):
                    return
                sent = await self.sender.send_parse_result(selection_event, result)
                if sent:
                    await self.sender.search_selections.clear(
                        event, selection_id, recall=True
                    )
            except Exception as exc:
                logger.warning("Failed to parse selected search item: %s", exc)
                await selection_event.send(
                    selection_event.plain_result(
                        "The selected media could not be parsed."
                    )
                )
            finally:
                await self.sender.search_selections.clear(
                    event, selection_id, recall=False
                )

        try:
            await wait_selection(event, selection_filter)
        except TimeoutError:
            logger.info("Search result selection timed out for %s", command)
        return replacement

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
            LoginStatus.BROWSER_COOKIE_REQUIRED: "平台要求官网浏览器签发的标识。请在插件设置中补充 Cookie 后重试，小红书需要 a1，知乎需要 x-du-bid",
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
        if await self._handle_quality_reply(event, session_id):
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
        parse_kwargs = {
            "before_parse": before_parse,
            "channel_card": channel_card,
            "send_result": partial(self._send_or_prompt, event),
        }
        if search_card is not None:
            parse_kwargs["search_card"] = search_card
        await self.service.parse_message(text, session_id, **parse_kwargs)

    @filter.llm_tool(name="search_media")
    async def llm_search_media(
        self,
        event: AstrMessageEvent,
        keyword: str,
        platform: str = "",
    ) -> str:
        """Search supported platforms and return media candidates with parseable URLs.

        Args:
            keyword(string): Search phrase for the media.
            platform(string): Optional platform identifier such as bilibili, douyin,
                or acfun. When omitted, searches platforms in configured order and
                uses the first non-empty batch.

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
            batch = await self.service.search_batch(
                keyword,
                platform_name=platform_name,
                count=self.cfg.search.result_limit,
            )
        except Exception:
            logger.exception("Media search failed")
            return "Media search failed."

        results = batch.results
        if not results:
            attempted = ", ".join(batch.attempted_platforms) or "none"
            return f"No matching media found. Platforms tried: {attempted}."

        platform_names = {item.name: item.display_name for item in platforms}
        lines = [
            f"Search platform: {platform_names.get(batch.platform, batch.platform)}",
            f"Platforms tried: {', '.join(batch.attempted_platforms)}",
            "Choose the candidate that best matches the user's request, then call parse_media_url with its URL to send the parsed media.",
        ]
        for index, result in enumerate(results, start=1):
            details = [result.title]
            if result.author:
                details.append(f"Author: {result.author}")
            if result.duration:
                details.append(f"Duration: {result.duration}")
            if result.subtitle:
                details.append(result.subtitle)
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
            result = await self.service.parse_url(url)
            sent = await self.sender.send_parse_result(event, result)
            if not sent:
                return "Media parsing completed, but sending failed."
            return "Media parsed and sent successfully."
        except Exception as exc:
            logger.error("[LLM Tool] Failed to parse URL %s: %s", url, exc)
            return f"Failed to parse media URL: {exc}"
