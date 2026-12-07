import re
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
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.session_waiter import SessionController, session_waiter

from .core.config import PluginConfig
from .core.models import LoginStatus, ParseResult
from .core.search_renderer import SearchCandidateRenderer
from .core.sender import MessageSender
from .core.service import ParserService
from .core.utils.arbiter import ArbiterContext, EmojiLikeArbiter
from .core.utils.share import extract_json_url
from .core.web_controller import WebController


class ParserPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config, context=context)
        self.service = ParserService(self.cfg)
        self.sender = MessageSender(self.cfg, self.service)
        self.search_renderer = SearchCandidateRenderer(self.cfg)
        self.arbiter = EmojiLikeArbiter()
        self.web_controller = WebController(context, self.cfg, self.service)

    async def initialize(self) -> None:
        """Start the parser service when AstrBot loads the plugin."""
        await self.service.initialize()

    async def terminate(self) -> None:
        """Stop the parser service when AstrBot unloads the plugin."""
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

    @filter.command("解析搜索")
    async def search_items(self, event: AstrMessageEvent, query: GreedyStr):
        """解析搜索 <平台> <关键词>"""
        parts = query.strip().split(maxsplit=1)
        platforms = self.service.searchable_platforms()
        if len(parts) < 2:
            options = "、".join(
                f"{platform.display_name} ({platform.name})" for platform in platforms
            )
            yield event.plain_result(
                f"用法：解析搜索 <平台> <关键词>。支持搜索的平台：{options or '暂无'}"
            )
            return

        platform_query, search_term = parts
        platform = next(
            (
                item
                for item in platforms
                if platform_query.casefold()
                in (item.name.casefold(), item.display_name.casefold())
            ),
            None,
        )
        if platform is None:
            yield event.plain_result("该平台未启用搜索，请检查平台名称")
            return

        try:
            results = await self.service.search(platform.name, search_term, count=10)
        except Exception as exc:
            logger.warning("Platform search failed for %s: %s", platform.name, exc)
            yield event.plain_result("搜索失败，请稍后重试")
            return
        if not results:
            yield event.plain_result("没有找到相关内容")
            return

        try:
            image = await self.search_renderer.render(
                results, thumbnail_loader=self.service.search_thumbnail
            )
            yield event.chain_result([Image.fromBytes(image)])
        except Exception:
            logger.exception("Failed to render parser search candidates")
            lines = [f"{platform.display_name} 搜索结果"]
            lines.extend(
                f"{index}. {item.title}\n   {item.subtitle}"
                for index, item in enumerate(results, start=1)
            )
            yield event.plain_result("\n".join(lines))

        session_id = event.unified_msg_origin
        sender_id = event.get_sender_id()

        @session_waiter(timeout=60)
        async def wait_selection(
            controller: SessionController,
            selection_event: AstrMessageEvent,
        ) -> None:
            if (
                selection_event.unified_msg_origin != session_id
                or selection_event.get_sender_id() != sender_id
            ):
                return
            value = selection_event.message_str.strip()
            if not value.isdigit():
                return
            index = int(value) - 1
            if not 0 <= index < len(results):
                return
            controller.stop()
            try:
                await self.parse_and_send(selection_event, results[index].url)
            except Exception as exc:
                logger.warning("Failed to parse selected search item: %s", exc)
                await selection_event.send(
                    selection_event.plain_result("所选内容解析失败，请检查链接后重试")
                )

        try:
            await wait_selection(event)
        except TimeoutError:
            logger.info("Search result selection timed out for %s", platform.name)
        finally:
            event.stop_event()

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

        for seg in chain:
            if isinstance(seg, Json) and (url := extract_json_url(seg.data)):
                text = url
                break

        reply_seg = next((seg for seg in chain if isinstance(seg, Reply)), None)
        if rules.enable_reply_parse and reply_seg and reply_seg.chain:
            reply_texts = []
            for seg in reply_seg.chain:
                if isinstance(seg, Plain):
                    reply_texts.append(seg.text)
                elif isinstance(seg, Json):
                    reply_texts.append(extract_json_url(seg.data))
            reply_text = "".join(value for value in reply_texts if value)
            if reply_text:
                text = reply_text

        before_parse = (
            partial(self._compete, event)
            if isinstance(event, AiocqhttpMessageEvent) and not event.is_private_chat()
            else None
        )
        result = await self.service.parse_message(
            text, session_id, before_parse=before_parse
        )
        if result is not None:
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
