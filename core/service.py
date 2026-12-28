"""Coordinate parser operations for the plugin."""

import asyncio
import hashlib
import re
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Sequence
from contextlib import AsyncExitStack, aclosing
from dataclasses import replace
from functools import partial
from typing import cast

from astrbot.api import logger

from .cache import (
    CommentPageKey,
    Page,
    PagePosition,
    ParserCache,
    PostKey,
    SearchPageKey,
)
from .config import PluginConfig
from .exception import ParseException, SizeLimitException, UnsupportedLinkError
from .models import (
    AudioContent,
    Author,
    Comment,
    CommentThread,
    Content,
    FileContent,
    GalleryContent,
    ImageContent,
    LinkContent,
    LoginEvent,
    LoginStatus,
    MarkdownContent,
    MediaSource,
    MediaUpdate,
    Platform,
    PollContent,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from .models.login import LoginCredential
from .parsers import BaseParser
from .parsers.base import LoginFlow
from .utils.debounce import Debouncer
from .utils.translate import TranslationService

type ParseCandidate = tuple[str, Callable[[], Awaitable[Post | None]]]


class ParserService:
    """Coordinate parsing, deduplication, and platform login."""

    def __init__(self, config: PluginConfig) -> None:
        self._config = config
        self._cache = ParserCache()
        self.translator = TranslationService(config)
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
        """Start the configured parsers."""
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
            self._cache = ParserCache()
            self.translator = TranslationService(self._config)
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
            self._cache.invalidate_platform(name)
        # Retain the instance so work already using its session can finish.
        self._refresh_parser_routes()

    async def terminate(self) -> None:
        """Cancel active loads and close the parsers' resources."""
        resources, self._resources = self._resources, None
        self._login_flows.clear()
        tasks = (*self._media_tasks, *self._login_tasks)
        for task in tasks:
            task.cancel()
        await self._cache.aclose()
        await self.translator.aclose()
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

    def set_platform_cookies(
        self, platform_name: str, cookies: str, *, expected: str | None = None
    ) -> bool:
        """Save credentials and invalidate results from the previous credentials.

        Args:
            platform_name: Platform whose credentials are being replaced.
            cookies: Complete cookie text to save.
            expected: Previous cookie text required for a conditional update.

        Returns:
            Whether the replacement was saved.
        """
        saved = self._config.set_cookies(platform_name, cookies, expected=expected)
        if saved:
            self._cache.invalidate_platform(platform_name)
        return saved

    def _cache_scope(self, platform_name: str) -> str:
        item = getattr(self._config.parser, platform_name, None)
        cookies = getattr(item, "cookies", None) or ""
        return hashlib.sha256(cookies.encode("utf-8", "surrogatepass")).hexdigest()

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

    async def parse_url(self, url: str, *, platform_name: str | None = None) -> Post:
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
            parser = self.get_parser(platform_name)
            if parser is None:
                raise UnsupportedLinkError(f"Parser is disabled: {platform_name}")
            try:
                keyword, match = parser.search_url(url)
            except ParseException as exc:
                raise UnsupportedLinkError(str(exc)) from exc
            return await self._parse_match(parser, keyword, match)

        matched = self._match_text(url)
        if matched is None:
            raise UnsupportedLinkError(f"未匹配到支持的解析器: {url}")
        keyword, match = matched
        return await self._parse_match(self._parser_map[keyword], keyword, match)

    async def _parse_match(
        self, parser: BaseParser, keyword: str, match: re.Match[str]
    ) -> Post:
        platform = parser.platform.name
        collection = self._config.collection
        # A handler can read query parameters outside the regex match.
        source_id = hashlib.sha256(
            match.string.encode("utf-8", "surrogatepass")
        ).hexdigest()
        key = PostKey(
            platform=platform,
            access_scope=self._cache_scope(platform),
            content_type=keyword,
            source_id=source_id,
            variant=f"{collection.max_comments}:{collection.fetch_comment_replies}",
        )

        return await self._cache.get_post(
            key,
            load=partial(parser.parse, keyword, match),
            should_store=lambda post: "quality_prompt" not in (post.extra or {}),
        )

    async def parse_search_result(self, candidate: Post) -> Post:
        """Parse a selected post and fill in metadata from its search result.

        Args:
            candidate: The post selected from the platform search.

        Returns:
            The parsed post with any missing metadata filled from the candidate.

        Raises:
            UnsupportedLinkError: The candidate has no parseable link.
        """
        if not candidate.url:
            raise UnsupportedLinkError("Search result has no URL")
        post = await self.parse_url(
            candidate.url, platform_name=candidate.platform.name
        )
        author = post.author or candidate.author
        if post.author is not None and candidate.author is not None:
            detail_author, search_author = post.author, candidate.author
            same_author = (
                detail_author.source_id == search_author.source_id
                if detail_author.source_id and search_author.source_id
                else not (detail_author.name and search_author.name)
                or detail_author.name == search_author.name
            )
            if same_author:
                author = Author(
                    name=detail_author.name or search_author.name,
                    avatar=detail_author.avatar or search_author.avatar,
                    description=detail_author.description or search_author.description,
                    source_id=detail_author.source_id or search_author.source_id,
                    profile_url=detail_author.profile_url or search_author.profile_url,
                )
        return replace(
            post,
            source_id=post.source_id or candidate.source_id,
            title=post.title or candidate.title,
            author=author,
            url=post.url or candidate.url,
            timestamp=post.timestamp
            if post.timestamp is not None
            else candidate.timestamp,
            updated_at=post.updated_at
            if post.updated_at is not None
            else candidate.updated_at,
            tags=post.tags or candidate.tags,
            contents=post.contents if post.contents is not None else candidate.contents,
            cover=post.cover or candidate.cover,
            summary=post.summary or candidate.summary,
            duration=post.duration if post.duration is not None else candidate.duration,
            view_count=post.view_count
            if post.view_count is not None
            else candidate.view_count,
            comment_count=post.comment_count
            if post.comment_count is not None
            else candidate.comment_count,
            like_count=post.like_count
            if post.like_count is not None
            else candidate.like_count,
            favorite_count=post.favorite_count
            if post.favorite_count is not None
            else candidate.favorite_count,
            share_count=post.share_count
            if post.share_count is not None
            else candidate.share_count,
            approximate_counts=post.approximate_counts or candidate.approximate_counts,
            extra=candidate.extra | post.extra,
        )

    async def get_comment_page(
        self, platform_name: str, thread: CommentThread, position: PagePosition | None
    ) -> Page[Comment]:
        """Load one page for a comment thread from a parsed post.

        Args:
            platform_name: Enabled parser that advertised the thread.
            thread: Platform comment resource.
            position: Continuation position, or None for the first page.

        Returns:
            The complete available page in platform order.

        Raises:
            UnsupportedLinkError: The parser or comment collection is disabled.
        """
        parser = self.get_parser(platform_name)
        if parser is None or self._config.collection.max_comments <= 0:
            raise UnsupportedLinkError("Comment collection is unavailable")
        key = CommentPageKey(
            platform=platform_name,
            access_scope=self._cache_scope(platform_name),
            resource_id=thread.source_id,
            resource_type=thread.kind,
            position=position,
            page_size=self._config.collection.max_comments,
        )

        async def load() -> Page[Comment]:
            page = await parser.get_comment_page(thread, position)
            if position is not None and page.next_position == position:
                raise ParseException("Comment pagination did not advance")
            return page

        return await self._cache.get_comment_page(key, load=load)

    async def load_media(
        self,
        *,
        sources: Iterable[MediaSource],
        timeout: float | None = None,
    ) -> AsyncGenerator[MediaUpdate, None]:
        """Load selected media and report each outcome as soon as it is ready.

        Args:
            sources: Media sources selected by the caller.
            timeout: Optional time limit per source, in seconds, after it starts.

        Yields:
            A local file or an error for each distinct source.
        """

        async def load(source: MediaSource) -> MediaUpdate:
            try:
                async with self._media_slots, asyncio.timeout(timeout):
                    path = await source.get_path()
                    if (
                        source.size_bytes is not None
                        and source.size_bytes > self._config.max_size
                    ):
                        raise SizeLimitException
            except Exception as error:
                return MediaUpdate(source, error=error)
            return MediaUpdate(
                source, path=path, size_bytes=source.size_bytes, format=source.format
            )

        tasks = [asyncio.create_task(load(source)) for source in dict.fromkeys(sources)]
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

    def _post_fingerprint(self, post: Post) -> str:
        """Compute the post fingerprint used for message deduplication.

        Args:
            post: Parsed post to fingerprint.

        Returns:
            A digest of the fields used to identify duplicate posts.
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
                if isinstance(content, GalleryContent):
                    add_contents(content.items)
                elif isinstance(content, PostReferenceContent):
                    add(content.relation)
                    add(self._post_fingerprint(content.post))
                elif isinstance(content, (AudioContent, VideoContent)):
                    add(content.duration)
                elif isinstance(content, FileContent):
                    add(content.source.filename)
                    add(content.description)
                elif isinstance(content, ImageContent):
                    add(content.description)
                    add(content.alt)
                elif isinstance(content, (TextContent, MarkdownContent)):
                    add(content.text)
                elif isinstance(content, (LinkContent, PollContent)):
                    add(content.plain_text)
                elif isinstance(content, StickerContent):
                    add(content.alt)

        add(post.platform.name)
        add(post.url)
        add(post.timestamp)
        if post.author:
            add(post.author.name)

        add_contents(post.contents or ())

        return digest.hexdigest()

    async def parse_message(
        self,
        text: str,
        session_id: str,
        *,
        before_parse: Callable[[], Awaitable[bool]] | None = None,
        preferred: ParseCandidate | None = None,
        fallback: ParseCandidate | None = None,
        send_post: Callable[[Post], Awaitable[bool]] | None = None,
    ) -> Post | None:
        """Parse the first supported link and optionally deliver the post.

        Args:
            text: Text extracted from the message.
            session_id: Unified message origin used for deduplication.
            before_parse: Optional arbitration callback run after selecting a parse.
            preferred: Deduplication key and parse callback given priority over text.
            fallback: Deduplication key and parse callback used if text has no match.
                The key is also recorded when this callback finds no distinct post.
            send_post: Delivery callback. When supplied, deduplication is recorded
                only if the callback confirms delivery. Otherwise, parsing is sufficient.

        Returns:
            The parsed post on success, or None when skipped or delivery failed.
        """
        used_fallback = False
        if preferred is not None:
            link, parse = preferred
        elif text and (matched := self._match_text(text)):
            keyword, match = matched
            link = match.group(0)
            parse = partial(
                self._parse_match, self._parser_map[keyword], keyword, match
            )
        elif fallback is not None:
            link, parse = fallback
            used_fallback = True
        else:
            return None
        if before_parse is not None and not await before_parse():
            return None

        link_key = f"link:{link}"
        with self._debouncer.claim(session_id, link_key) as link_claimed:
            if not link_claimed:
                logger.warning(f"[parser] Skipping duplicate link: {link}")
                return None
            try:
                post = await parse()
            except Exception:
                # Keep the cooldown behavior for fallback cards even when the
                # lookup fails, matching the previous None-return path.
                if used_fallback:
                    self._debouncer.record(session_id, link_key)
                raise
            if post is None:
                if used_fallback:
                    self._debouncer.record(session_id, link_key)
                raise ParseException("未解析到可发送内容，请稍后再试")
            fingerprint = self._post_fingerprint(post)
            post_key = f"res:{fingerprint}"
            with self._debouncer.claim(session_id, post_key) as post_claimed:
                if not post_claimed:
                    logger.warning(
                        f"[parser] Skipping duplicate resource: {fingerprint}"
                    )
                    if used_fallback:
                        self._debouncer.record(session_id, link_key)
                    return None
                prompt = (post.extra or {}).get("quality_prompt")
                if prompt and send_post is not None:
                    async def finalize_quality(success: bool) -> None:
                        if success:
                            self._debouncer.record(session_id, link_key, post_key)
                        else:
                            self._debouncer.forget(session_id, link_key, post_key)

                    prompt["finalize"] = finalize_quality
                    if not await send_post(post):
                        return None
                    # The menu is pending, so only suppress another menu for
                    # the same link until the eventual delivery is resolved.
                    self._debouncer.record(session_id, link_key)
                else:
                    if send_post is not None and not await send_post(post):
                        return None
                    self._debouncer.record(session_id, link_key, post_key)
        return post

    def get_parser(self, platform_name: str) -> BaseParser | None:
        """Find an enabled parser by platform identifier.

        Args:
            platform_name: Exact parser identifier.

        Returns:
            The active parser instance, if available.
        """
        return self._parsers.get(platform_name)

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

    async def search_with_fallback(
        self,
        keyword: str,
        *,
        platform_name: str = "",
        page: int = 1,
        count: int = 10,
    ) -> list[Post]:
        """Search one platform or fall back through searchable platforms in order.

        Args:
            keyword: Search phrase.
            platform_name: Optional exclusive platform identifier.
            page: One-based result page.
            count: Requested batch size for each platform.

        Returns:
            The first non-empty list of posts, or an empty list if none match.

        Raises:
            UnsupportedLinkError: The requested platform is disabled or cannot search.
        """
        platforms = self.searchable_platforms()
        if platform_name:
            platforms = [item for item in platforms if item.name == platform_name]
            if not platforms:
                raise UnsupportedLinkError(
                    f"Search is unavailable for platform: {platform_name}"
                )

        for platform in platforms:
            try:
                results = await self.search(
                    platform.name, keyword, page=page, count=count
                )
            except Exception:
                continue
            if results:
                return results
        return []

    async def search(
        self,
        platform_name: str,
        keyword: str,
        *,
        page: int = 1,
        count: int = 10,
    ) -> list[Post]:
        """Search items with an enabled platform parser.

        Args:
            platform_name: Exact parser identifier.
            keyword: Search phrase.
            page: One-based result page.
            count: Requested batch size.

        Raises:
            UnsupportedLinkError: The parser is disabled or does not search.
        """
        parser = self.get_parser(platform_name)
        if parser is None or not parser.supports_search:
            raise UnsupportedLinkError(
                f"Search is unavailable for platform: {platform_name}"
            )
        key = SearchPageKey(
            platform=platform_name,
            access_scope=self._cache_scope(platform_name),
            keyword=keyword,
            position=page,
            page_size=count,
        )

        async def load() -> Page[Post]:
            return Page(tuple(await parser.search(keyword, page=page, count=count)))

        # List-based search adapters may return an empty list after an upstream error.
        result = await self._cache.get_search_page(key, load=load, cache_empty=False)
        return list(result.items)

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
                            saved = self.set_platform_cookies(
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
        if not valid:
            self._cache.invalidate_platform(platform_name)
        self._cookie_checks[platform_name] = (
            hashlib.sha256(cookies.encode()).digest(),
            status,
        )
        return status
