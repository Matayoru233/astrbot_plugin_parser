# main.py

import asyncio
import re
import time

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

from .core.arbiter import ArbiterContext, EmojiLikeArbiter
from .core.clean import CacheCleaner
from .core.config import PluginConfig
from .core.debounce import Debouncer
from .core.download import Downloader
from .core.exception import ParseException
from .core.parsers import BaseParser, BilibiliParser
from .core.quality_prompt import (
    QualityChoice,
    QualityPromptManager,
)
from .core.render import Renderer
from .core.sender import MessageSender
from .core.utils import extract_json_url, redact_url_params


class ParserPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config, context=context)
        # 渲染器
        self.renderer = Renderer(self.cfg)
        # 下载器
        self.downloader = Downloader(self.cfg)
        # 防抖器
        self.debouncer = Debouncer(self.cfg)
        # 消息幂等表：{message_id: 处理时间}，防止同一消息被重复派发时处理多次
        self._handled_msgs: dict[str, float] = {}
        # 仲裁器
        self.arbiter = EmojiLikeArbiter()
        # 消息发送器
        self.sender = MessageSender(self.cfg, self.renderer)
        # 缓存清理器
        self.cleaner = CacheCleaner(self.cfg)
        # 关键词 -> Parser 映射
        self.parser_map: dict[str, BaseParser] = {}
        # 关键词 -> 正则 列表
        self.key_pattern_list: list[tuple[str, re.Pattern[str]]] = []
        # 解析前询问音质：按 (会话, 发送者) 保存待选状态，30 秒超时
        self.quality_prompts = QualityPromptManager(
            timeout=float(self.cfg.quality_prompt_timeout or 30)
        )

    async def initialize(self):
        """加载、重载插件时触发"""
        # 加载渲染器资源
        await asyncio.to_thread(Renderer.load_resources)
        # 注册解析器
        self._register_parser()

    async def terminate(self):
        """插件卸载时触发"""
        # 关下载器里的会话
        await self.downloader.close()
        # 关所有解析器里的会话 (去重后的实例)
        unique_parsers = set(self.parser_map.values())
        for parser in unique_parsers:
            await parser.close_session()
        # 取消所有待选音质任务，避免重载后旧任务还去发消息
        self.quality_prompts.cancel_all()
        # 关缓存清理器
        await self.cleaner.stop()

    def _register_parser(self):
        """注册解析器（以 parser.enable 为唯一启用来源）"""
        # 所有 Parser 子类
        all_subclass = BaseParser.get_all_subclass()
        enabled_platforms = set(self.cfg.parser.enabled_platforms())

        enabled_classes: list[type[BaseParser]] = []
        enabled_names: list[str] = []
        for cls in all_subclass:
            platform_name = cls.platform.name

            if platform_name not in enabled_platforms:
                logger.debug(f"[parser] 平台未启用或未配置: {platform_name}")
                continue

            enabled_classes.append(cls)
            enabled_names.append(platform_name)

            # 一个平台一个 parser 实例
            parser = cls(self.cfg, self.downloader)
            # 注入上下文，供需要调用大模型的解析器使用（如翻译）
            parser.context = self.context

            # 关键词 → parser
            for keyword, _ in cls._key_patterns:
                self.parser_map[keyword] = parser

        logger.debug(f"启用平台: {'、'.join(enabled_names) if enabled_names else '无'}")

        # -------- 关键词-正则表（统一生成） --------
        patterns: list[tuple[str, re.Pattern[str]]] = []

        for cls in enabled_classes:
            for kw, pat in cls._key_patterns:
                patterns.append((kw, re.compile(pat) if isinstance(pat, str) else pat))

        # 长关键词优先，避免短词抢匹配
        patterns.sort(key=lambda x: -len(x[0]))

        self.key_pattern_list = patterns

        logger.debug(f"[parser] 关键词-正则对已生成: {[kw for kw, _ in patterns]}")

    def _get_parser_by_type(self, parser_type):
        for parser in self.parser_map.values():
            if isinstance(parser, parser_type):
                return parser
        raise ValueError(f"未找到类型为 {parser_type} 的 parser 实例")

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """消息的统一入口"""
        umo = event.unified_msg_origin

        # 消息级幂等：同一 message_id 只处理一次。
        # 与链接/资源防抖不同，用户主动重发同一个链接属于不同消息，仍会正常处理。
        raw_msg = getattr(event, "message_obj", None)
        msg_id = str(getattr(raw_msg, "message_id", "") or "")
        if msg_id:
            now = time.time()
            for k, ts in list(self._handled_msgs.items()):
                if ts < now - 120:
                    self._handled_msgs.pop(k, None)
            # 不同平台的 message_id 可能只是群内递增的短整数，跨群/跨平台会碰撞，
            # 加统一消息来源前缀保证幂等键全局唯一
            dedupe_key = f"{umo}:{msg_id}"
            if dedupe_key in self._handled_msgs:
                logger.warning(f"[消息去重] 消息 {msg_id} 重复派发，已跳过")
                return
            self._handled_msgs[dedupe_key] = now

        # 白名单
        if self.cfg.whitelist and umo not in self.cfg.whitelist:
            return

        # 黑名单
        if self.cfg.blacklist and umo in self.cfg.blacklist:
            return

        # 消息链
        chain = event.get_messages()
        if not chain:
            return

        seg1 = chain[0]
        text = event.message_str

        # 音质选择的回复优先处理：只认发起人 + 同会话
        if await self._handle_quality_reply(event, umo):
            return

        # 指定机制：专门@其他bot的消息不解析
        self_id = event.get_self_id()
        mentioned_ids: set[str] = set()
        for seg in chain:
            if isinstance(seg, At):
                mentioned_ids.add(str(seg.qq))
            elif isinstance(seg, Plain):
                mentioned_ids.update(re.findall(r"<@!?([^>\s]+)>", seg.text))
        if (
            self.cfg.require_at_in_group
            and not isinstance(event, AiocqhttpMessageEvent)
            and event.get_message_type() == MessageType.GROUP_MESSAGE
            and self_id not in mentioned_ids
        ):
            return
        if (
            mentioned_ids
            and self_id not in mentioned_ids
            and "qq_official" not in mentioned_ids
        ):
            return

        # 卡片解析：扫描整条消息链，兼容 @ + JSON 卡片等组合消息。
        card_data: dict | None = None
        for seg in chain:
            if not isinstance(seg, Json):
                continue
            parsed_url = extract_json_url(seg.data)
            logger.debug(f"解析Json组件: {parsed_url}")
            card_data = seg.data
            if parsed_url:
                text = parsed_url
                break

        # 引用解析
        reply_seg = next((seg for seg in chain if isinstance(seg, Reply)), None)
        if self.cfg.enable_reply_parse and reply_seg and reply_seg.chain:
            reply_texts = []
            for seg in reply_seg.chain:
                if isinstance(seg, Plain):
                    reply_texts.append(seg.text)
                elif isinstance(seg, Json):
                    reply_texts.append(extract_json_url(seg.data))
            if reply_texts:
                reply_text = "".join(t for t in reply_texts if t)
                if reply_text:
                    text = reply_text

        if not text:
            if card_data is not None:
                logger.debug(f"[卡片诊断] 未能从卡片中提取到链接，原始内容: {card_data}")
            return

        # 核心匹配逻辑 ：关键词 + 正则双重判定，汇集了所有解析器的正则对。
        keyword: str = ""
        searched: re.Match[str] | None = None
        for kw, pat in self.key_pattern_list:
            if kw not in text:
                continue
            if m := pat.search(text):
                keyword, searched = kw, m
                break
        if searched is None:
            if card_data is not None:
                logger.debug(f"[卡片诊断] 卡片链接未被任何解析器认领: {text}")
            return
        logger.debug(f"匹配结果: {keyword}, {searched}")

        # 仲裁机制
        if isinstance(event, AiocqhttpMessageEvent) and not event.is_private_chat():
            raw = event.message_obj.raw_message
            if not isinstance(raw, dict):
                logger.warning(f"Unexpected raw_message type: {type(raw)}")
                return
            is_win = await self.arbiter.compete(
                bot=event.bot,
                ctx=ArbiterContext(
                    message_id=int(raw["message_id"]),
                    msg_time=int(raw["time"]),
                    self_id=int(raw["self_id"]),
                ),
            )
            if not is_win:
                logger.debug("Bot在仲裁中输了, 跳过解析")
                return
            logger.debug("Bot在仲裁中胜出, 准备解析...")

        # 基于link防抖
        link = searched.group(0)
        if self.debouncer.hit_link(umo, link):
            logger.warning(f"[链接防抖] 链接 {link} 在防抖时间内，跳过解析")
            return

        # 解析
        try:
            parse_res = await self.parser_map[keyword].parse(keyword, searched)
        except ParseException as exc:
            logger.warning(f"解析失败 [{keyword}]: {exc.message}")
            await self._reply_parse_error(event, f"解析失败：{exc.message}")
            return
        except Exception as exc:
            logger.error(f"解析异常 [{keyword}]: {exc}", exc_info=True)
            await self._reply_parse_error(event, self._friendly_error(exc))
            return

        # 需要用户先选音质：发提示并挂起，选完再真正下载
        prompt = (parse_res.extra or {}).get("quality_prompt") if parse_res else None
        if prompt:
            await self._ask_quality(event, umo, prompt)
            return

        # 没抛异常、但也没有任何可发送的内容：同样按失败处理
        # 平台页面结构变化、内容被删除时会走到这里，静默不发送会让用户以为插件没反应
        if parse_res is None or parse_res.is_empty:
            name = self.parser_map[keyword].platform.display_name
            logger.warning(
                f"解析结果为空 [{keyword}]: title={getattr(parse_res, 'title', None)!r} "
                f"url={getattr(parse_res, 'url', None)!r}"
            )
            await self._reply_parse_error(
                event, f"解析失败：{name} 未解析到内容，可能是页面结构变化或内容已删除"
            )
            return

        # 基于资源ID防抖
        resource_id = parse_res.get_resource_id()
        if self.debouncer.hit_resource(umo, resource_id):
            logger.warning(f"[资源防抖] 资源 {resource_id} 在防抖时间内，跳过发送")
            return

        # 发送
        await self.sender.send_parse_result(event, parse_res)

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
            # 只有发起人再发歌曲链接、触发 register() 时才顶掉旧任务。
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
        """解析失败时向会话发送一条提示消息。

        与「提示下载失败项」开关（show_download_fail_tip）统一控制：
        关闭后所有失败提示（下载失败 + 解析失败）均不再发送，仅记日志。
        """
        if not self.cfg.show_download_fail_tip:
            logger.info(f"失败提示开关已关闭，跳过发送: {message}")
            return
        try:
            # 提示里若回显了 URL，去掉查询串（xsec_token 等分享凭证不应进群）
            await event.send(event.chain_result([Plain(redact_url_params(message))]))
        except Exception as exc:
            logger.warning(f"发送解析失败提示失败: {exc}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("开启解析")
    async def open_parser(self, event: AstrMessageEvent):
        """开启当前会话的解析"""
        umo = event.unified_msg_origin
        self.cfg.remove_blacklist(umo)
        yield event.plain_result("当前会话的解析已开启")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("关闭解析")
    async def close_parser(self, event: AstrMessageEvent):
        """关闭当前会话的解析"""
        umo = event.unified_msg_origin
        self.cfg.add_blacklist(umo)
        yield event.plain_result("当前会话的解析已关闭")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("登录B站", alias={"blogin", "登录b站"})
    async def login_bilibili(self, event: AstrMessageEvent):
        """扫码登录B站"""
        parser: BilibiliParser = self._get_parser_by_type(BilibiliParser)  # type: ignore
        qrcode = await parser.login.login_with_qrcode()
        yield event.chain_result([Image.fromBytes(qrcode)])
        async for msg in parser.login.check_qr_state():
            yield event.plain_result(msg)

    async def parse_url(self, url: str):
        """供其他插件调用的公开解析 API：传入 URL 解析并返回 ParseResult 对象"""
        for kw, pat in self.key_pattern_list:
            if kw in url and (m := pat.search(url)):
                return await self.parser_map[kw].parse(kw, m)
        raise ValueError(f"未匹配到支持的解析器: {url}")

    async def parse_and_send(self, event: AstrMessageEvent, url: str) -> bool:
        """供其他插件调用的公开方法：解析指定 URL 并直接发送至 event 对应会话"""
        result = await self.parse_url(url)
        return await self.sender.send_parse_result(event, result)

    @filter.llm_tool(name="parse_media_url")
    async def llm_parse_media_url(self, event: AstrMessageEvent, url: str) -> str:
        """
        解析用户提供的视频、图集或音频链接并自动发送解析结果。

        Args:
            url(string): 待解析的视频或图文等媒体链接
        """
        try:
            await self.parse_and_send(event, url)
            return "链接解析成功并已发送"
        except Exception as e:
            logger.error(f"[LLM Tool] 解析链接失败: {url}, error: {e}")
            return f"解析链接失败: {e}"
