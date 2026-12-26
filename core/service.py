"""Coordinate parser operations for the plugin."""

import asyncio
import hashlib
import re
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Sequence
from contextlib import AsyncExitStack, aclosing
from functools import partial
from pathlib import Path
from stat import S_ISREG
from typing import cast

from astrbot.api import logger

from .config import PluginConfig
from .exception import ParseException, SizeLimitException, UnsupportedLinkError
from .long_text import CARD_TEXT_LIMIT, apply_long_text_rule
from .models import (
    AudioContent,
    Content,
    FileContent,
    GraphicsContent,
    ImageContent,
    LinkContent,
    LoginEvent,
    LoginStatus,
    MediaSource,
    MediaUpdate,
    ParseResult,
    Platform,
    PollContent,
    QuoteContent,
    SearchBatch,
    SearchResult,
    StickerContent,
    TextContent,
    VideoContent,
)
from .models.login import LoginCredential
from .parsers import BaseParser, QQChannelParser
from .parsers.base import LoginFlow
from .renderer import Renderer
from .utils.debounce import Debouncer
from .utils.share import (
    QQChannelCard,
    QQShareCard,
    normalize_card_title,
    search_title_keywords,
)


class ParserService:
    """Coordinate parsing, deduplication, and platform login."""

    def __init__(self, config: PluginConfig) -> None:
        self._config = config
        self.renderer = Renderer(config, self._load_card_media)
        self._debouncer = Debouncer(config)
        self._resources: AsyncExitStack | None = None
        self._parser_map: dict[str, BaseParser] = {}
        self._key_patterns: list[tuple[str, re.Pattern[str]]] = []
        self._login_flows: dict[str, tuple[Platform, LoginFlow]] = {}
        self._active_logins: dict[
            str, AsyncGenerator[LoginEvent | LoginCredential, None]
        ] = {}
        self._login_tasks: set[asyncio.Future[LoginEvent | LoginCredential | None]] = (
            set()
        )
        self._cookie_checks: dict[str, tuple[bytes, str]] = {}
        self._instances: dict[str, BaseParser] = {}
        self._parsers: dict[str, BaseParser] = {}
        self._media_slots = asyncio.Semaphore(8)
        self._media_tasks: set[asyncio.Task[MediaUpdate]] = set()

    async def initialize(self) -> None:
        """Load rendering assets and start the configured parsers."""
        await asyncio.to_thread(self.renderer.load_resources)
        if self._resources is not None:
            return

        enabled = set(self._config.parser.enabled_platforms())
        instances: dict[str, BaseParser] = {}
        async with AsyncExitStack() as resources:
            for cls in BaseParser.get_all_subclass():
                if cls.platform.name not in enabled:
                    continue
                parser = cls(self._config)
                instances[parser.platform.name] = parser
                resources.push_async_callback(parser.close_session)
            self._instances = instances
            self._refresh_parser_routes()
            self._resources = resources.pop_all()

    def _refresh_parser_routes(self) -> None:
        self._parsers = {
            name: self._instances[name]
            for name in self._config.parser.enabled_platforms()
            if name in self._instances
        }
        parser_map: dict[str, BaseParser] = {}
        key_patterns: list[tuple[str, re.Pattern[str]]] = []
        login_flows: dict[str, tuple[Platform, LoginFlow]] = {}
        for cls in BaseParser.get_all_subclass():
            name = cls.platform.name
            parser = self._parsers.get(name)
            if parser is None:
                continue
            if parser.login_flow is not None:
                login_flows[name] = self._login_flows.get(name) or (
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

    def set_platform_enabled(
        self, parser_type: type[BaseParser], enabled: bool
    ) -> None:
        """Persist and apply a platform switch to the live service.

        Args:
            parser_type: Registered parser class with an existing config entry.
            enabled: Whether to register its parsing, search, and login routes.

        Raises:
            RuntimeError: The parser service is unavailable.
            OSError: The configuration could not be saved.
        """
        resources = self._resources
        if resources is None:
            raise RuntimeError("Parser service is unavailable")

        name = parser_type.platform.name
        item = getattr(self._config.parser, name)
        if enabled and name not in self._instances:
            parser = parser_type(self._config)
            resources.push_async_callback(parser.close_session)
            self._instances[name] = parser

        previous = item.enable
        if previous is not enabled:
            item.enable = enabled
            try:
                self._config.save_config()
            except OSError:
                item.enable = previous
                raise
        # Retain the instance so work already using its session can finish.
        self._refresh_parser_routes()

    async def terminate(self) -> None:
        """Cancel media loads and close the parsers' resources."""
        resources, self._resources = self._resources, None
        self._login_flows.clear()
        tasks = (*self._media_tasks, *self._login_tasks)
        for task in tasks:
            task.cancel()
        pending = cast("tuple[Awaitable[object], ...]", tasks)
        await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.gather(
            *(updates.aclose() for updates in self._active_logins.values()),
            return_exceptions=True,
        )

        self._parser_map.clear()
        self._key_patterns.clear()
        self._cookie_checks.clear()
        self._parsers.clear()
        self._instances.clear()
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

    async def parse_url(
        self, url: str, *, platform_name: str | None = None
    ) -> ParseResult:
        """Parse an explicitly requested link.

        Args:
            url: Link or platform-specific identifier to parse.
            platform_name: Restrict matching to this enabled parser when provided.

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
            result = await parser.parse(keyword, match)
        else:
            matched = self._match_text(url)
            if matched is None:
                raise UnsupportedLinkError(f"未匹配到支持的解析器: {url}")
            keyword, match = matched
            result = await self._parser_map[keyword].parse(keyword, match)
        self._apply_long_text(result)
        return result

    def _apply_long_text(self, result: ParseResult) -> None:
        """Apply the shared card and forward rule to every platform.

        A parser that declares ``card_text_limit`` in its own config wins over the
        global send setting. Truncation stays on when the preview card is disabled:
        the body must still be split every 1200 characters, or QQ cuts it off.
        """
        parser = self._parsers.get(result.platform.name)
        platform_limit = getattr(getattr(parser, "mycfg", None), "card_text_limit", None)
        # 小黑盒配置里的 0 约定为「跟随全局」，不能按 0=不限制处理
        if (
            platform_limit is not None
            and int(platform_limit) == 0
            and result.platform.name == "xiaoheihe"
        ):
            platform_limit = None
        global_limit = getattr(self._config.send, "card_text_limit", None)
        # An old config without the key reads None; it is not 0, which means no limit.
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
        # 卡片只是预览：媒体连不上时不无限等，超时后按无图卡片继续渲染
        async with aclosing(
            self.load_media(
                result,
                sources=(source,),
                timeout=self._config.network.common_timeout,
            )
        ) as updates:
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
                elif isinstance(content, (LinkContent, PollContent, QuoteContent)):
                    add(content.plain_text)
                elif isinstance(content, StickerContent):
                    add(content.fallback_text)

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
        channel_card: QQChannelCard | None = None,
        search_card: QQShareCard | None = None,
        send_result: Callable[[ParseResult], Awaitable[bool]] | None = None,
    ) -> ParseResult | None:
        """Parse the first supported link and optionally deliver the result.

        Args:
            text: Text extracted from the message.
            session_id: Unified message origin used for deduplication.
            before_parse: Optional arbitration callback run after a link matches.
            channel_card: Public QQ Channel fields associated with the selected message.
            search_card: Title-only QQ share card resolved through a platform search.
            send_result: Delivery callback. When supplied, deduplication is recorded
                only if the callback confirms delivery. Otherwise, parsing is sufficient.

        Returns:
            The parsed result on success, or None when skipped or delivery failed.
        """
        channel = self._parsers.get("qqchannel") if channel_card else None
        search_fallback = False
        if channel_card and isinstance(channel, QQChannelParser):
            link = channel_card.url
            parse = partial(channel.parse_card, channel_card)
        elif text and (matched := self._match_text(text)):
            keyword, match = matched
            link = match.group(0)
            parse = partial(self._parser_map[keyword].parse, keyword, match)
        elif search_card is not None and self._search_card_fallback_enabled():
            link = (
                f"search:{search_card.platform}:"
                f"{normalize_card_title(search_card.title)}"
            )
            search_fallback = True
            parse = partial(self.parse_search_card, search_card)
        else:
            return None
        if before_parse is not None and not await before_parse():
            return None

        link_key = f"link:{link}"
        with self._debouncer.claim(session_id, link_key) as link_claimed:
            if not link_claimed:
                logger.warning(f"[parser] Skipping duplicate link: {link}")
                return None
            result = await parse()
            if result is None:
                if search_fallback:
                    # Cool down title cards even when the search found nothing,
                    # so repeated identical cards do not re-query the platform.
                    self._debouncer.record(session_id, link_key)
                return None
            # The chat entry point must apply the long-text rule too, not just the
            # WebUI and public API paths that go through parse_url.
            self._apply_long_text(result)
            resource_id = self._get_resource_id(result)
            resource_key = f"res:{resource_id}"
            with self._debouncer.claim(session_id, resource_key) as resource_claimed:
                if not resource_claimed:
                    logger.warning(
                        f"[parser] Skipping duplicate resource: {resource_id}"
                    )
                    if search_fallback:
                        # The resource already exists; cool down this title card too
                        # so repeated copies do not search and parse it again.
                        self._debouncer.record(session_id, link_key)
                    return None
                if send_result is not None and not await send_result(result):
                    return None
                self._debouncer.record(session_id, link_key, resource_key)
        return result

    def _search_card_fallback_enabled(self) -> bool:
        """Return whether title-only share cards may trigger a platform search."""
        value = getattr(self._config.rules, "search_card_fallback", None)
        return value is None or bool(value)

    async def parse_search_card(self, card: QQShareCard) -> ParseResult | None:
        """Resolve a title-only share card through a platform title search.

        This mirrors the last-resort degradation used when a share card carries no
        URL: search the platform by its title, and only accept a result whose title
        matches the card title exactly.

        Args:
            card: Platform and title detected from the share card.

        Returns:
            The parsed result, or None when the platform cannot search or no result
            matches the card title exactly.
        """
        parser = self._parsers.get(card.platform)
        if parser is None or not parser.supports_search:
            return None
        target = normalize_card_title(card.title)
        if not target:
            return None
        for keyword in search_title_keywords(card.title):
            try:
                results = await parser.search(
                    keyword, count=self._config.search.result_limit
                )
            except Exception as exc:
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
                if normalize_card_title(result.title) == target
            ]
            if not matches:
                continue
            for result in matches:
                try:
                    parsed = await self.parse_url(
                        result.url, platform_name=card.platform
                    )
                except Exception as exc:
                    # Try the next exact-title candidate if this one cannot be parsed.
                    logger.warning(
                        "[parser] Share card candidate parse failed for %s: %s",
                        result.url,
                        exc,
                    )
                    continue
                if parsed is not None:
                    return parsed
            # Exact candidates existed for this keyword; recall is fine, stop.
            return None
        logger.info(
            "[parser] No exact title match for %s share card: %s",
            card.platform,
            card.title,
        )
        return None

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
        results = await parser.search(keyword, page=page, count=count)
        return results[:count]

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
        if platform_name in self._active_logins:
            yield LoginEvent(LoginStatus.BUSY)
            return
        previous_cookies = self._config.get_cookies(platform_name)
        updates = login_flow()
        self._active_logins[platform_name] = updates
        try:
            async with aclosing(updates):
                while self._login_flows.get(platform_name) is entry:
                    pending = asyncio.ensure_future(anext(updates, None))
                    self._login_tasks.add(pending)
                    try:
                        update = await pending
                    finally:
                        self._login_tasks.discard(pending)
                    if (
                        update is None
                        or self._login_flows.get(platform_name) is not entry
                    ):
                        return
                    if isinstance(update, LoginCredential):
                        try:
                            saved = self._config.set_cookies(
                                platform_name, update.cookies, expected=previous_cookies
                            )
                        except OSError as exc:
                            logger.warning(
                                "Could not save %s login (%s)",
                                platform_name,
                                type(exc).__name__,
                            )
                            saved = False
                        if saved:
                            self._cookie_checks[platform_name] = (
                                hashlib.sha256(update.cookies.encode()).digest(),
                                "valid",
                            )
                        yield LoginEvent(
                            LoginStatus.SUCCESS if saved else LoginStatus.SAVE_FAILED
                        )
                        return
                    yield update
        finally:
            self._active_logins.pop(platform_name, None)

    def credential_status(self, platform_name: str) -> str | None:
        """Return the local credential state for a configured platform.

        Args:
            platform_name: Exact platform identifier.

        Returns:
            The credential state, or None for platforms without a cookie setting.
        """
        item = getattr(self._config.parser, platform_name)
        if "cookies" not in item.raw_data() and platform_name not in self._login_flows:
            return None
        cookies = self._config.get_cookies(platform_name)
        if not cookies.strip():
            return "missing"
        fingerprint, status = self._cookie_checks.get(
            platform_name, (b"", "unverified")
        )
        if fingerprint == hashlib.sha256(cookies.encode()).digest():
            return status
        return "unverified"

    def can_check_login(self, platform_name: str) -> bool:
        """Return whether the enabled parser can check its credentials.

        Args:
            platform_name: Exact platform identifier.

        Returns:
            Whether the platform exposes a credential check.
        """
        parser = self._parsers.get(platform_name)
        return parser is not None and parser.check_login is not None

    async def check_login(self, platform_name: str) -> str:
        """Verify the configured credentials and retain the result for this value.

        Args:
            platform_name: Exact platform identifier with a credential check.

        Returns:
            The credential status, including temporary verification errors.
        """
        check = self._parsers[platform_name].check_login
        if check is None:
            return "unavailable"
        cookies = self._config.get_cookies(platform_name)
        if not cookies.strip():
            return "missing"
        try:
            valid = await asyncio.wait_for(check(cookies), timeout=15)
        except Exception as exc:
            logger.warning(
                "Could not check %s login (%s)", platform_name, type(exc).__name__
            )
            return "unavailable"
        if cookies != self._config.get_cookies(
            platform_name
        ) or not self.can_check_login(platform_name):
            return self.credential_status(platform_name) or "unavailable"
        if valid is None:
            return "unavailable"
        status = "valid" if valid else "invalid"
        self._cookie_checks[platform_name] = (
            hashlib.sha256(cookies.encode()).digest(),
            status,
        )
        return status
