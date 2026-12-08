import re
from dataclasses import replace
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
from astrbot.core.utils.session_waiter import SessionController, session_waiter

from .core.config import PluginConfig
from .core.exception import ParseException
from .core.models import LoginStatus, ParseResult
from .core.quality_prompt import QualityChoice, QualityPromptManager
from .core.search_renderer import SearchCandidateRenderer
from .core.sender import MessageSender
from .core.service import ParserService
from .core.utils.arbiter import ArbiterContext, EmojiLikeArbiter
from .core.utils.selection import SearchSelectionFilter
from .core.utils.share import (
    extract_json_url,
    extract_qq_card_url,
    redact_url_params,
)
from .core.web_controller import WebController

"""搜索结果候选的有效期（秒），超时后需重新搜索"""


def _requires_mention(
    event: AstrMessageEvent, mentioned_ids: set[str], self_id: str
) -> bool:
    """群聊是否必须先 @ 机器人。

    完全由「解析规则 → 艾特触发」开关控制，对所有平台一视同仁：
    开关打开时群聊必须 @ 机器人才解析，关闭时直接发链接即可。
    """
    return (
        event.get_message_type() == MessageType.GROUP_MESSAGE
        and self_id not in mentioned_ids
        and "qq_official" not in mentioned_ids
    )


class ParserPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config, context=context)
        self.service = ParserService(self.cfg, context)
        self.sender = MessageSender(self.cfg, self.service)
        self.search_renderer = SearchCandidateRenderer(self.cfg)
        self.arbiter = EmojiLikeArbiter()
        self.web_controller = WebController(context, self.cfg, self.service)
        self.quality_prompts = QualityPromptManager(
            timeout=float(self.cfg.send.quality_prompt_timeout or 30)
        )

    async def initialize(self) -> None:
        """Start the parser service when AstrBot loads the plugin."""
        await self.service.initialize()

    async def terminate(self) -> None:
        """Stop the parser service when AstrBot unloads the plugin."""
        self.quality_prompts.cancel_all()
        await self.web_controller.close()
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
                    selection_event.plain_result("所选内容解析失败，请检查链接后重试")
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
    @filter.command("解析登录")
    async def login(self, event: AstrMessageEvent, search_term: GreedyStr):
        """解析登录 <平台搜索词>"""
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

        chain = event.get_messages()
        if not chain:
            return

        text = event.message_str
        # 音质选择的回复优先处理：只认发起人 + 同会话
        if await self._handle_quality_reply(event, session_id):
            return
        self_id = event.get_self_id()
        mentioned_ids: set[str] = set()
        for seg in chain:
            if isinstance(seg, At):
                mentioned_ids.add(str(seg.qq))
            elif isinstance(seg, Plain):
                mentioned_ids.update(re.findall(r"<@!?([^>\s]+)>", seg.text))
        if rules.require_at_in_group and _requires_mention(
            event, mentioned_ids, self_id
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
        for seg in chain:
            if isinstance(seg, Json) and (url := extract_json_url(seg.data)):
                text = url
                break
        else:
            if is_qq_official:
                text = extract_qq_card_url(text, raw_data) or text

        reply_seg = next((seg for seg in chain if isinstance(seg, Reply)), None)
        if rules.enable_reply_parse and reply_seg:
            reply_texts = []
            for seg in reply_seg.chain or []:
                if isinstance(seg, Plain):
                    reply_texts.append(seg.text)
                elif isinstance(seg, Json):
                    reply_texts.append(extract_json_url(seg.data))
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
                reply_text = extract_qq_card_url(reply_text, quoted_data) or reply_text
            if reply_text:
                text = reply_text

        before_parse = (
            partial(self._compete, event)
            if isinstance(event, AiocqhttpMessageEvent) and not event.is_private_chat()
            else None
        )
        try:
            result = await self.service.parse_message(
                text, session_id, before_parse=before_parse
            )
        except ParseException as exc:
            await self._reply_parse_error(event, f"解析失败：{exc.message}")
            return
        except Exception as exc:
            logger.error(f"解析异常: {exc}", exc_info=True)
            await self._reply_parse_error(event, self._friendly_error(exc))
            return

        if result is None:
            return
        # 需要用户先选音质：发提示并挂起，选完再真正下载
        prompt = (result.extra or {}).get("quality_prompt")
        if prompt:
            await self._ask_quality(event, session_id, prompt)
            return
        await self.sender.send_parse_result(event, result)

    @filter.llm_tool(name="parse_media_url")
    async def llm_parse_media_url(self, event: AstrMessageEvent, url: str) -> str:
        """解析用户提供的视频、图集或音频链接并自动发送解析结果。

        Args:
            url(string): 待解析的媒体链接
        """
        try:
            if not await self.parse_and_send(event, url):
                return "链接解析完成，但消息发送失败"
            return "链接解析成功并已发送"
        except Exception as e:
            logger.error(f"[LLM Tool] Failed to parse URL {url}: {e}")
            return f"解析链接失败: {e}"

    async def parse_url(self, url: str) -> ParseResult:
        """Parse a URL for other AstrBot plugins.

        Args:
            url: Link or platform-specific identifier to parse.

        Returns:
            The parsed media and metadata.
        """
        return await self.service.parse_url(url)

    async def parse_and_send(self, event: AstrMessageEvent, url: str) -> bool:
        """Parse a URL and send the result to the event's session.

        Args:
            event: The AstrBot event whose session receives the result.
            url: Link or platform-specific identifier to parse.

        Returns:
            The result reported by the message sender.
        """
        result = await self.parse_url(url)
        return await self.sender.send_parse_result(event, result)

    async def _ask_quality(
        self, event: AstrMessageEvent, umo: str, prompt: dict
    ) -> None:
        """发一条音质选择提示，并把这次解析挂起。"""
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
        """处理音质选择回复；返回 True 表示这条消息已被消费。"""
        sender_id = str(event.get_sender_id())
        if not self.quality_prompts.get(umo, sender_id):
            return False
        quality = self.quality_prompts.match_reply(
            umo, sender_id, event.message_str
        )
        if not quality:
            # 不是选择：放行普通消息，保留待选状态与超时兜底。
            return False
        try:
            result = await self.quality_prompts.choose(umo, sender_id, quality)
        except ParseException as exc:
            logger.warning(f"[音质选择] 解析失败: {exc.message}")
            await self._reply_parse_error(event, f"解析失败：{exc.message}")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[音质选择] 按 {quality} 重新解析异常: {exc}", exc_info=True)
            await self._reply_parse_error(event, self._friendly_error(exc))
            return True
        if result is None:
            return False
        await self.sender.send_parse_result(event, result)
        return True

    async def _reply_parse_error(self, event: AstrMessageEvent, message: str):
        """解析失败时向会话发送提示，与 show_download_fail_tip 开关统一控制。"""
        if not self.cfg.send.show_download_fail_tip:
            logger.info(f"失败提示开关已关闭，跳过发送: {message}")
            return
        try:
            # 提示里若回显 URL，去掉查询串（xsec_token 等分享凭证不应进群）
            await event.send(event.chain_result([Plain(redact_url_params(message))]))
        except Exception as exc:
            logger.warning(f"发送解析失败提示失败: {exc}")

    @staticmethod
    def _friendly_error(exc: Exception) -> str:
        """把非 ParseException 的异常转成用户可读的中文提示。"""
        msg = str(exc)
        low = msg.lower()
        if (
            "failed to connect" in low
            or "could not connect" in low
            or "cannot connect" in low
            or "connection" in low
        ):
            return "解析失败：网络连接异常，请稍后重试"
        if "timeout" in low or "timed out" in low:
            return "解析失败：请求超时，请稍后重试"
        if "decode" in low or "encoding" in low or "codec" in low:
            return "解析失败：页面编码异常"
        return f"解析失败：{msg[:200]}"
