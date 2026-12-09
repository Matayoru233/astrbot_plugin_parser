"""Coordinate parser operations for the plugin."""

import asyncio
import hashlib
import re
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Sequence
from contextlib import AsyncExitStack, aclosing
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING

from astrbot.api import logger

if TYPE_CHECKING:
    from astrbot.api.star import Context

from .config import PluginConfig
from .exception import ParseException, SizeLimitException, UnsupportedLinkError
from .long_text import CARD_TEXT_LIMIT, apply_long_text_rule
from .models import (
    AudioContent,
    Content,
    FileContent,
    GraphicsContent,
    ImageContent,
    LoginEvent,
    MediaSource,
    MediaUpdate,
    ParseResult,
    Platform,
    SearchBatch,
    SearchResult,
    TextContent,
    VideoContent,
)
from .parsers import BaseParser
from .parsers.base import LoginFlow
from .renderer import Renderer
from .utils.debounce import Debouncer


def _is_connection_error(exc: BaseException) -> bool:
    """判断是否为「连不上」类错误；超时不重试（链路是通的，重试只会翻倍等待）。"""
    if isinstance(exc, ConnectionError):
        return True
    text = str(exc).lower()
    return any(
        token in text
        for token in (
            "failed to connect",
            "could not connect",
            "connection refused",
            "connection reset",
        )
    )


def _bilibili_error_text(exc: BaseException) -> str | None:
    """Translate only bilibili-api response errors, not arbitrary ``code`` attrs."""
    try:
        from bilibili_api.exceptions import ResponseCodeException
    except ImportError:
        return None
    if not isinstance(exc, ResponseCodeException):
        return None
    code = getattr(exc, "code", None)
    if not isinstance(code, int):
        return None
    return _api_error_text(code, str(exc))


def _api_error_text(code: int, raw: str) -> str:
    """把 B 站接口错误码翻成中文，避免原样透传「啥都木有」。"""
    mapping = {
        -400: "请求参数有误",
        -403: "无权访问，可能需要登录或大会员",
        -404: "该内容不存在或已被删除",
        -412: "请求被风控拦截，请稍后再试",
        -509: "请求过于频繁，请稍后再试",
        -10403: "该内容存在地区限制，当前网络无法访问",
    }
    reason = mapping.get(code)
    if reason:
        return f"B站：{reason}（错误码 {code}）"
    return f"B站接口错误 {code}：{raw}"


class ParserService:
    """Coordinate parsing, deduplication, and platform login."""

    def __init__(self, config: PluginConfig, context: "Context | None" = None) -> None:
        self._config = config
        # 解析器需要 AstrBot 上下文才能调用大模型翻译；上游不传，本分支注入
        self._context = context
        self.renderer = Renderer(config, self._load_card_media)
        self._debouncer = Debouncer(config)
        self._resources: AsyncExitStack | None = None
        self._parser_map: dict[str, BaseParser] = {}
        self._key_patterns: list[tuple[str, re.Pattern[str]]] = []
        self._login_flows: dict[str, tuple[Platform, LoginFlow]] = {}
        self._parsers: dict[str, BaseParser] = {}
        self._media_slots = asyncio.Semaphore(8)
        self._media_tasks: set[asyncio.Task[MediaUpdate]] = set()

    async def initialize(self) -> None:
        """Load rendering assets and start the configured parsers."""
        await asyncio.to_thread(self.renderer.load_resources)
        if self._resources is not None:
            return

        enabled = set(self._config.parser.enabled_platforms())
        parser_map: dict[str, BaseParser] = {}
        key_patterns: list[tuple[str, re.Pattern[str]]] = []
        login_flows: dict[str, tuple[Platform, LoginFlow]] = {}
        parsers: dict[str, BaseParser] = {}
        async with AsyncExitStack() as resources:
            for cls in BaseParser.get_all_subclass():
                if cls.platform.name not in enabled:
                    continue

                parser = cls(self._config)
                # 翻译等能力需要 AstrBot 的上下文（获取已配置的大模型）
                parser.context = getattr(self, "_context", None)
                parsers[parser.platform.name] = parser
                resources.push_async_callback(parser.close_session)
                if parser.login_flow is not None:
                    login_flows[parser.platform.name] = (
                        parser.platform,
                        parser.login_flow,
                    )

                # Later registrations retain precedence for shared keywords.
                for keyword, pattern in cls._key_patterns:
                    parser_map[keyword] = parser
                    key_patterns.append((keyword, pattern))

            key_patterns.sort(key=lambda entry: -len(entry[0]))
            self._parser_map = parser_map
            self._key_patterns = key_patterns
            self._login_flows = login_flows
            self._parsers = {
                name: parsers[name]
                for name in self._config.parser.enabled_platforms()
                if name in parsers
            }
            self._resources = resources.pop_all()

    async def terminate(self) -> None:
        """Cancel media loads and close the parsers' resources."""
        tasks = tuple(self._media_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        resources, self._resources = self._resources, None
        self._parser_map.clear()
        self._key_patterns.clear()
        self._login_flows.clear()
        self._parsers.clear()
        if resources is not None:
            await resources.aclose()

    def _match_text(self, text: str) -> tuple[str, re.Match[str]] | None:
        """Find the first match, checking longer keywords first.

        Args:
            text: Message text or an explicit URL.

        Returns:
            The matching keyword and regex match, or None.
        """
        for keyword, pattern in self._key_patterns:
            if keyword in text and (match := pattern.search(text)):
                return keyword, match
        return None

    async def _parse_with_recovery(
        self, parser: BaseParser, keyword: str, match: re.Match[str]
    ) -> ParseResult:
        """解析器调用：连接类错误按配置重试，B 站错误码翻译成中文。"""
        retries = getattr(self._config.network, "download_retry_times", 1)
        try:
            retries = int(retries if retries is not None else 1)
        except (TypeError, ValueError):
            retries = 1
        retries = max(0, min(retries, 3))

        for attempt in range(retries + 1):
            try:
                return await parser.parse(keyword, match)
            except Exception as exc:
                if bilibili_error := _bilibili_error_text(exc):
                    raise ParseException(bilibili_error) from exc
                if attempt >= retries or not _is_connection_error(exc):
                    raise
                logger.warning(
                    f"[parser] 连接失败，1 秒后重试 ({attempt + 1}/{retries}): {exc}"
                )
                await asyncio.sleep(1)

    async def parse_url(
        self,
        url: str,
        *,
        platform_name: str | None = None,
        quality: str | None = None,
        defer_quality: bool = False,
    ) -> ParseResult:
        """Parse an explicitly requested link.

        Args:
            url: Link or platform-specific identifier to parse.
            platform_name: Restrict matching to this enabled parser when provided.
            quality: Preferred audio quality key chosen by the caller.
            defer_quality: Return the selectable quality list instead of
                downloading. Used by the plugin view, which lets the user pick
                a quality before the real parse runs.

        Returns:
            Metadata and media sources, ready for on-demand loading.

        Raises:
            ValueError: No enabled parser matches the link.
        """
        if platform_name is not None:
            parser = self._parsers.get(platform_name)
            if parser is None:
                raise UnsupportedLinkError(f"Parser is disabled: {platform_name}")
            try:
                keyword, match = parser.search_url(url)
            except ParseException as exc:
                raise UnsupportedLinkError(str(exc)) from exc
            result = await self._parse_with_recovery(parser, keyword, match)
        else:
            matched = self._match_text(url)
            if matched is None:
                raise UnsupportedLinkError(f"未匹配到支持的解析器: {url}")
            keyword, match = matched
            result = await self._parse_with_recovery(
                self._parser_map[keyword], keyword, match
            )
        # 非交互入口（LLM 工具、WebUI 测试页）无法挂起等用户回复，直接按默认音质解析
        if prompt := (result.extra or {}).get("quality_prompt"):
            options = prompt["options"]
            selected = (quality or "").lower()
            if selected not in {key for key, _ in options}:
                selected = prompt["default"]
            if defer_quality and quality is None:
                # 只把可选音质交给前端展示，真正下载等用户选完再来一次。
                # quality_prompt 里是 rebuild 回调，不能进 JSON，这里换成纯数据。
                result.extra["quality_options"] = [
                    {"value": key, "label": label} for key, label in options
                ]
                result.extra["quality_default"] = prompt["default"]
                result.extra.pop("quality_prompt", None)
                self._apply_long_text(result)
                return result
            result = await prompt["rebuild"](selected)
        self._apply_long_text(result)
        return result

    def _apply_long_text(self, result: ParseResult) -> None:
        """Apply the shared card/forward rule to every platform.

        平台自己声明了 ``card_text_limit`` 时优先，否则用发送设置里的全局值。
        关闭预览卡片时也照常分段：正文仍要按 1200 字切开合并转发，
        否则一整段超长文本会被 QQ 客户端直接截掉。
        """
        parser = self._parsers.get(result.platform.name)
        platform_limit = getattr(getattr(parser, "mycfg", None), "card_text_limit", None)
        global_limit = self._config.send.card_text_limit
        # 旧配置缺字段时读到 None，不能当成 0（0 表示不限制），回落到默认值
        if global_limit is None:
            global_limit = CARD_TEXT_LIMIT
        limit = global_limit if platform_limit is None else int(platform_limit)
        apply_long_text_rule(result, limit=int(limit))

    async def load_media(
        self,
        result: ParseResult,
        *,
        sources: Iterable[MediaSource] | None = None,
        timeout: float | None = None,
    ) -> AsyncGenerator[MediaUpdate, None]:
        """Load selected media and report each outcome as soon as it is ready.

        Args:
            result: Parsed metadata and media sources.
            sources: Optional subset of sources to load from the result.
            timeout: Optional time limit per source, in seconds, after it starts.

        Yields:
            A local file or an error for each distinct source.
        """

        async def load(source: MediaSource) -> MediaUpdate:
            try:
                async with self._media_slots, asyncio.timeout(timeout):
                    path = await source.get_path()
                    info = path.stat()
                    if not S_ISREG(info.st_mode):
                        raise FileNotFoundError(path)
                    if info.st_size > self._config.max_size:
                        raise SizeLimitException
            except Exception as error:
                return MediaUpdate(source, error=error)
            return MediaUpdate(source, path=path, size_bytes=info.st_size)

        selected = sources if sources is not None else result.iter_media_sources()
        origins = dict.fromkeys(source.origin for source in selected)
        tasks = [asyncio.create_task(load(source)) for source in origins]
        self._media_tasks.update(tasks)
        try:
            for completed in asyncio.as_completed(tasks):
                yield await completed
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._media_tasks.difference_update(tasks)

    async def _load_card_media(
        self, result: ParseResult, source: MediaSource
    ) -> Path | None:
        """Resolve optional media for a card through the shared loading service.

        Args:
            result: Parsed result containing the source.
            source: Media to load.

        Returns:
            The local path, or None if the media could not be loaded.
        """
        async with aclosing(self.load_media(result, sources=(source,))) as updates:
            return (await anext(updates)).path

    def _get_resource_id(self, result: ParseResult) -> str:
        """Compute the resource fingerprint used for message deduplication.

        Args:
            result: Parsed content to fingerprint.

        Returns:
            A digest of the fields used to identify duplicate results.
        """
        digest = hashlib.blake2b(digest_size=8)

        def add(value: object) -> None:
            if value is not None:
                digest.update(str(value).encode("utf-8"))
            digest.update(b"|")

        def add_contents(contents: Sequence[Content]) -> None:
            add(len(contents))
            for content in contents:
                add(type(content).__name__)
                if isinstance(content, (AudioContent, VideoContent)):
                    add(content.duration)
                elif isinstance(content, FileContent):
                    add(content.name)
                elif isinstance(content, GraphicsContent):
                    add(content.text)
                    add(content.alt)
                elif isinstance(content, TextContent):
                    add(content.text)

        add(result.platform.name)
        add(result.url)
        add(result.timestamp)
        if result.author:
            add(result.author.name)

        add_contents(result.contents)
        add(len(result.send_groups))
        for group in result.send_groups:
            add_contents(group.contents)

        if result.repost:
            add(self._get_resource_id(result.repost))

        return digest.hexdigest()

    async def parse_message(
        self,
        text: str,
        session_id: str,
        *,
        before_parse: Callable[[], Awaitable[bool]] | None = None,
    ) -> ParseResult | None:
        """Parse the first supported link in a message, skipping duplicates.

        Args:
            text: Text extracted from the message.
            session_id: Unified message origin used for deduplication.
            before_parse: Optional arbitration callback run after a link matches.

        Returns:
            The parsed media and metadata, or None if parsing or sending is skipped.
        """
        if not text:
            return None

        matched = self._match_text(text)
        if matched is None:
            return None
        keyword, match = matched
        parser = self._parser_map[keyword]
        if before_parse is not None and not await before_parse():
            return None

        link = match.group(0)
        if self._debouncer.seen_link(session_id, link):
            logger.warning(f"[parser] Skipping duplicate link: {link}")
            return None

        result = await self._parse_with_recovery(parser, keyword, match)
        resource_id = self._get_resource_id(result)
        if self._debouncer.hit_resource(session_id, resource_id):
            logger.warning(f"[parser] Skipping duplicate resource: {resource_id}")
            return None
        self._apply_long_text(result)
        # 只有解析成功才记账；失败后用户在防抖期内重发同一链接仍应重试。
        self._debouncer.record_link(session_id, link)
        return result

    def enabled_platforms(self) -> list[Platform]:
        """Return the platforms loaded by the service."""
        return [parser.platform for parser in self._parsers.values()]

    def searchable_platforms(self) -> list[Platform]:
        """Return enabled platforms that implement search."""
        return [
            parser.platform
            for parser in self._parsers.values()
            if parser.supports_search
        ]

    async def search_batch(
        self,
        keyword: str,
        *,
        platform_name: str = "",
        page: int = 1,
        count: int = 10,
    ) -> SearchBatch:
        """Search one platform or fall back through searchable platforms in order.

        Args:
            keyword: Search phrase.
            platform_name: Optional exclusive platform identifier.
            page: One-based result page.
            count: Maximum number of results from a platform.

        Returns:
            Results, the matching platform, and platforms attempted in order.

        Raises:
            UnsupportedLinkError: The requested platform is disabled or cannot search.
        """
        platforms = self.searchable_platforms()
        if platform_name:
            platform = next(
                (item for item in platforms if item.name == platform_name), None
            )
            if platform is None:
                raise UnsupportedLinkError(
                    f"Search is unavailable for platform: {platform_name}"
                )
            platforms = [platform]

        attempted_platforms = []
        for platform in platforms:
            attempted_platforms.append(platform.name)
            try:
                results = await self.search(
                    platform.name, keyword, page=page, count=count
                )
            except Exception as exc:
                logger.warning("Platform search failed for %s: %s", platform.name, exc)
                continue
            if results:
                return SearchBatch(results, platform.name, attempted_platforms)
        return SearchBatch(attempted_platforms=attempted_platforms)

    async def search(
        self,
        platform_name: str,
        keyword: str,
        *,
        page: int = 1,
        count: int = 10,
    ) -> list[SearchResult]:
        """Search items with an enabled platform parser.

        Args:
            platform_name: Exact parser identifier.
            keyword: Search phrase.
            page: One-based result page.
            count: Maximum number of results.

        Raises:
            UnsupportedLinkError: The parser is disabled or does not search.
        """
        parser = self._parsers.get(platform_name)
        if parser is None or not parser.supports_search:
            raise UnsupportedLinkError(
                f"Search is unavailable for platform: {platform_name}"
            )
        return await parser.search(keyword, page=page, count=count)

    def search_thumbnail(self, result: SearchResult) -> ImageContent | None:
        """Create a parser-managed thumbnail component for a search result.

        Args:
            result: Search result whose thumbnail should be loaded.

        Returns:
            An image media component, or None when its parser has no thumbnail.
        """
        parser = self._parsers.get(result.platform)
        if parser is None:
            return None
        return parser.search_thumbnail(result)

    def find_login_platforms(self, query: str = "") -> list[Platform]:
        """Find enabled platforms with a login flow, preferring exact matches.

        Args:
            query: Full or partial platform name or display name, ignoring case.

        Returns:
            Matching platforms, or all login platforms when the query is blank.
        """
        query = query.strip().casefold()
        if not query:
            return [platform for platform, _ in self._login_flows.values()]

        exact_matches = []
        partial_matches = []
        for platform, _ in self._login_flows.values():
            names = (platform.name.casefold(), platform.display_name.casefold())
            if query in names:
                exact_matches.append(platform)
            elif any(query in name for name in names):
                partial_matches.append(platform)
        return exact_matches or partial_matches

    async def login(self, platform_name: str) -> AsyncGenerator[LoginEvent, None]:
        """Stream the selected platform's login events.

        Args:
            platform_name: Exact platform identifier returned by platform search.

        Yields:
            Login events, including any QR code and subsequent status updates.

        Raises:
            ValueError: The platform is unavailable for login.
        """
        entry = self._login_flows.get(platform_name)
        if entry is None:
            raise ValueError(f"Unsupported login platform: {platform_name}")

        _, login_flow = entry
        async with aclosing(login_flow()) as updates:
            async for update in updates:
                yield update
