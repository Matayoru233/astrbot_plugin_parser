"""Cache recent parser results for one service on a single event loop."""

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from time import monotonic

from .models import Comment, Post, Translation

type PagePosition = int | str


@dataclass(frozen=True, slots=True, kw_only=True)
class _ScopedKey:
    platform: str
    access_scope: str
    """A caller-supplied scope ID for public or credential-bound results."""


@dataclass(frozen=True, slots=True, kw_only=True)
class PostKey(_ScopedKey):
    """Identify a canonical post and an optional variant such as a video part."""

    content_type: str
    source_id: str
    variant: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchPageKey(_ScopedKey):
    """Identify one search page with the exact query and pagination parameters."""

    keyword: str
    sort: str = ""
    filters: tuple[tuple[str, str], ...] = ()
    """Filter pairs in canonical order."""
    position: PagePosition | None = None
    """Page number, offset, or opaque cursor; None starts pagination."""
    page_size: int | None = None
    """Requested size; None uses the upstream page size."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CommentPageKey(_ScopedKey):
    """Identify a comment page or a page of replies to one comment."""

    resource_type: str
    resource_id: str
    parent_id: str | None = None
    sort: str = ""
    position: PagePosition | None = None
    page_size: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class TranslationKey(_ScopedKey):
    """Identify one translation by provider, target language, and source text."""

    platform: str = ""
    access_scope: str = ""
    provider: str
    target_language: str
    content_digest: str


@dataclass(frozen=True, slots=True)
class Page[T]:
    """One complete upstream page in source order."""

    items: tuple[T, ...]
    next_position: PagePosition | None = None
    """Position of the next page; None means pagination stops here."""
    total: int | None = None
    """Display count reported by the source, when available."""
    first_page_only: bool = False
    """Whether the source only provides a preview of the first page."""

    def __post_init__(self) -> None:
        if self.first_page_only and self.next_position is not None:
            raise ValueError("A first-page-only result cannot have a next position")


class _CacheTable[K: _ScopedKey, V]:
    def __init__(self, *, ttl: float, capacity: int) -> None:
        self._ttl = ttl
        self._capacity = capacity
        self._entries: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self._pending: dict[K, asyncio.Task[V]] = {}
        self._tasks: set[asyncio.Task[object]] = set()
        self._closed = False

    async def get(
        self,
        key: K,
        *,
        load: Callable[[], Awaitable[V]],
        should_store: Callable[[V], bool] | None = None,
    ) -> V:
        if self._closed:
            raise RuntimeError("Parser cache is closed")
        if entry := self._cached_entry(key):
            return deepcopy(entry[1])
        task = self._pending.get(key)
        if task is None:
            task = self._start_load(key, load, should_store)
        result = await asyncio.shield(task)
        if should_store is not None and not should_store(result):
            return result
        return deepcopy(result)

    def _cached_entry(self, key: K) -> tuple[float, V] | None:
        if entry := self._entries.get(key):
            if entry[0] > monotonic():
                self._entries.move_to_end(key)
                return entry
            del self._entries[key]
        return None

    def _start_load(
        self,
        key: K,
        load: Callable[[], Awaitable[V]],
        should_store: Callable[[V], bool] | None,
    ) -> asyncio.Task[V]:
        async def snapshot() -> V:
            value = await load()
            if should_store is not None and not should_store(value):
                return value
            return deepcopy(value)

        task = asyncio.create_task(snapshot())
        self._pending[key] = task
        self._tasks.add(task)
        task.add_done_callback(
            lambda finished: self._finish_load(key, finished, should_store)
        )
        return task

    async def get_many(
        self,
        keys: Iterable[K],
        *,
        prepare_load: Callable[[list[K]], Callable[[], Awaitable[dict[K, V]]] | None],
        should_store: Callable[[V], bool],
    ) -> dict[K, V]:
        if self._closed:
            raise RuntimeError("Parser cache is closed")
        values: dict[K, V] = {}
        pending: dict[K, asyncio.Task[V]] = {}
        missing: list[K] = []
        for key in dict.fromkeys(keys):
            if entry := self._cached_entry(key):
                values[key] = deepcopy(entry[1])
            elif task := self._pending.get(key):
                pending[key] = task
            else:
                missing.append(key)

        if missing and (load := prepare_load(missing)) is not None:

            async def load_batch() -> dict[K, V]:
                return await load()

            batch = asyncio.create_task(load_batch())
            self._tasks.add(batch)
            batch.add_done_callback(self._tasks.discard)

            async def get_value(key: K) -> V:
                return (await asyncio.shield(batch))[key]

            for key in missing:
                pending[key] = self._start_load(
                    key, lambda key=key: get_value(key), should_store
                )

        if pending:
            results = await asyncio.gather(
                *(asyncio.shield(task) for task in pending.values())
            )
            values.update(zip(pending, map(deepcopy, results), strict=True))
        return values

    def detach_load(self, key: K) -> None:
        self._pending.pop(key, None)

    def _finish_load(
        self, key: K, task: asyncio.Task[V], should_store: Callable[[V], bool] | None
    ) -> None:
        self._tasks.discard(task)
        failed = task.cancelled() or task.exception() is not None
        if self._pending.get(key) is not task:
            return
        del self._pending[key]
        if failed:
            return
        value = task.result()
        if should_store is not None and not should_store(value):
            return

        now = monotonic()
        for expired in [
            key for key, (expiry, _) in self._entries.items() if expiry <= now
        ]:
            del self._entries[expired]
        self._entries[key] = (now + self._ttl, value)
        if len(self._entries) > self._capacity:
            self._entries.popitem(last=False)

    def invalidate_platform(self, platform: str) -> None:
        for entries in (self._entries, self._pending):
            for key in [key for key in entries if key.platform == platform]:
                del entries[key]

    async def aclose(self) -> None:
        self._closed = True
        self._entries.clear()
        self._pending.clear()
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class ParserCache:
    """Keep independent LRU tables for post details, search, and comments.

    Loads for the same key share one task. Loaders should raise on upstream
    failures and return an empty page only for a successful empty response.
    Snapshots share lazy media sources with the original result.
    """

    def __init__(self) -> None:
        self._posts = _CacheTable[PostKey, Post](ttl=900, capacity=128)
        self._search_pages = _CacheTable[SearchPageKey, Page[Post]](
            ttl=120, capacity=64
        )
        self._comment_pages = _CacheTable[CommentPageKey, Page[Comment]](
            ttl=180, capacity=512
        )

    async def get_post(
        self,
        key: PostKey,
        *,
        load: Callable[[], Awaitable[Post]],
        should_store: Callable[[Post], bool] | None = None,
    ) -> Post:
        """Return a snapshot of a post detail.

        Args:
            key: The post identity and its access scope.
            load: Fetch the post detail, including inline comments, on a cache miss.
            should_store: Optional predicate to decide whether to cache the loaded post.

        Returns:
            A copy of the cached or newly loaded post.
        """
        return await self._posts.get(key, load=load, should_store=should_store)

    async def get_search_page(
        self,
        key: SearchPageKey,
        *,
        load: Callable[[], Awaitable[Page[Post]]],
        cache_empty: bool = True,
    ) -> Page[Post]:
        """Return one search result page.

        Args:
            key: Query and pagination parameters within an access scope.
            load: Fetch the complete search page on a cache miss.
            cache_empty: Whether an empty result from this loader is authoritative.

        Returns:
            The ordered candidates and continuation information.
        """
        return await self._search_pages.get(
            key,
            load=load,
            should_store=None if cache_empty else lambda page: bool(page.items),
        )

    async def get_comment_page(
        self, key: CommentPageKey, *, load: Callable[[], Awaitable[Page[Comment]]]
    ) -> Page[Comment]:
        """Return one page of comments or replies.

        Args:
            key: Comment resource and pagination parameters within an access scope.
            load: Fetch the complete comment page on a cache miss.

        Returns:
            The ordered comments and continuation information.
        """
        return await self._comment_pages.get(key, load=load)

    def invalidate_platform(self, platform: str) -> None:
        """Discard entries and detach pending loads for a platform.

        Args:
            platform: The platform identifier across all access scopes.
        """
        self._posts.invalidate_platform(platform)
        self._search_pages.invalidate_platform(platform)
        self._comment_pages.invalidate_platform(platform)

    async def aclose(self) -> None:
        """Clear the cache and cancel outstanding loader tasks."""
        await asyncio.gather(
            self._posts.aclose(),
            self._search_pages.aclose(),
            self._comment_pages.aclose(),
        )


class TranslationCache:
    """Cache successful translations independently of parser result caches."""

    def __init__(self, *, ttl: float = 3600, capacity: int = 512) -> None:
        self._table = _CacheTable[TranslationKey, Translation | None](
            ttl=ttl, capacity=capacity
        )
        self._waiters: dict[TranslationKey, dict[asyncio.Task[object], int]] = {}

    @contextmanager
    def _waiting_for(self, keys: tuple[TranslationKey, ...]) -> Iterator[None]:
        task = asyncio.current_task()
        assert task is not None
        # Check cancellation requests before the waiting coroutine unwinds.
        cancellation_count = task.cancelling()
        for key in keys:
            self._waiters.setdefault(key, {})[task] = cancellation_count
        try:
            yield
        finally:
            for key in keys:
                waiters = self._waiters[key]
                del waiters[task]
                if not waiters:
                    del self._waiters[key]

    def discard_if_unobserved(self, key: TranslationKey) -> bool:
        """Detach a pending load if no live caller still needs the translation.

        Args:
            key: Translation key being considered for dispatch.

        Returns:
            Whether the request can omit this key.
        """
        if any(
            task.cancelling() <= cancellation_count
            for task, cancellation_count in self._waiters.get(key, {}).items()
        ):
            return False
        self._table.detach_load(key)
        return True

    async def get(
        self, key: TranslationKey, *, load: Callable[[], Awaitable[Translation | None]]
    ) -> Translation | None:
        """Return a cached translation or coalesce concurrent loads.

        Failures and untranslatable results are not stored, so a later request
        can retry after the provider becomes available.
        """
        with self._waiting_for((key,)):
            return await self._table.get(
                key,
                load=load,
                should_store=lambda value: value is not None,
            )

    async def get_many(
        self,
        keys: Iterable[TranslationKey],
        *,
        prepare_load: Callable[
            [list[TranslationKey]],
            Callable[[], Awaitable[dict[TranslationKey, Translation | None]]] | None,
        ],
    ) -> dict[TranslationKey, Translation | None]:
        """Resolve individual entries, preparing one load for uncached keys.

        Args:
            keys: Translation keys to resolve.
            prepare_load: Prepare a loader for uncached keys, or skip those keys.

        Returns:
            Cached translations and the results of any started loads.
        """
        requested = tuple(dict.fromkeys(keys))
        with self._waiting_for(requested):
            return await self._table.get_many(
                requested,
                prepare_load=prepare_load,
                should_store=lambda value: value is not None,
            )

    async def aclose(self) -> None:
        """Clear entries and cancel outstanding translation requests."""
        await self._table.aclose()
