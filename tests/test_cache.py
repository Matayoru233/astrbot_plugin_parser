"""Behavioral tests for the parser result cache."""

import asyncio
from dataclasses import replace

import pytest

from data.plugins.astrbot_plugin_parser.core import cache as cache_module
from data.plugins.astrbot_plugin_parser.core.cache import (
    CommentPageKey,
    Page,
    ParserCache,
    PostKey,
    SearchPageKey,
    TranslationCache,
    TranslationKey,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    Comment,
    ImageContent,
    MediaSource,
    Platform,
    Post,
    PostReferenceContent,
    TextContent,
    Translation,
)

PLATFORM = Platform("example", "Example")
POST_KEY = PostKey(
    platform=PLATFORM.name, access_scope="public", content_type="video", source_id="42"
)
SEARCH_KEY = SearchPageKey(
    platform=PLATFORM.name, access_scope="public", keyword="example"
)
COMMENT_KEY = CommentPageKey(
    platform=PLATFORM.name,
    access_scope="public",
    resource_type="video",
    resource_id="42",
)


@pytest.mark.asyncio
async def test_cache_snapshots_isolate_post_and_comment_data(tmp_path):
    cache = ParserCache()
    source = MediaSource.from_path(tmp_path / "image.jpg")
    original = Post(
        PLATFORM,
        contents=[
            PostReferenceContent(
                Post(PLATFORM, contents=[TextContent("Original")]), relation="quote"
            )
        ],
        cover=ImageContent(source),
        comments=[Comment("Author")],
    )

    async def load_post():
        return original

    async def load_comments():
        return Page((Comment("Author", contents=(TextContent("More"),)),))

    first = await cache.get_post(POST_KEY, load=load_post)
    original.comments.clear()
    first.contents[0].post.contents[0].text = "Changed"
    first.cover.alt = "Changed"
    first.comments.clear()
    page = await cache.get_comment_page(COMMENT_KEY, load=load_comments)
    page.items[0].contents[0].text = "Changed"

    again = await cache.get_post(POST_KEY, load=load_post)
    assert again.contents[0].post.contents[0].text == "Original"
    assert again.cover.alt == ""
    assert again.cover.source is source
    assert [comment.author for comment in again.comments] == ["Author"]
    again_page = await cache.get_comment_page(COMMENT_KEY, load=load_comments)
    assert again_page.items[0].text == "More"


@pytest.mark.asyncio
async def test_search_cache_keeps_full_pages_and_separates_access_scopes():
    cache = ParserCache()
    key = replace(SEARCH_KEY, access_scope="account-a")
    second_key = replace(key, position="next")
    other_scope = replace(key, access_scope="account-b")
    loaded = []

    async def load(page_key):
        loaded.append(page_key)
        if page_key == key:
            return Page(
                tuple(Post(PLATFORM, source_id=str(i)) for i in range(30)),
                next_position="next",
                total=31,
            )
        return Page((Post(PLATFORM, source_id="last"),))

    for page_key in (key, second_key, other_scope, key):
        page = await cache.get_search_page(page_key, load=lambda: load(page_key))

    assert [item.source_id for item in page.items] == [str(i) for i in range(30)]
    assert page.next_position == "next"
    assert page.total == 31
    assert loaded == [key, second_key, other_scope]


@pytest.mark.asyncio
async def test_cache_evicts_least_recently_used_and_hits_do_not_extend_ttl(monkeypatch):
    cache = ParserCache()
    now = 0
    monkeypatch.setattr(cache_module, "monotonic", lambda: now)
    loaded = 0

    async def load():
        nonlocal loaded
        loaded += 1
        return Page(())

    keys = [replace(SEARCH_KEY, position=i) for i in range(65)]
    for key in keys[:-1]:
        await cache.get_search_page(key, load=load)
    now = 119
    await cache.get_search_page(keys[0], load=load)
    await cache.get_search_page(keys[-1], load=load)
    await cache.get_search_page(keys[0], load=load)
    assert loaded == 65
    await cache.get_search_page(keys[1], load=load)
    assert loaded == 66
    now = 120
    await cache.get_search_page(keys[0], load=load)
    assert loaded == 67


@pytest.mark.asyncio
async def test_same_key_shares_loader_after_one_waiter_is_cancelled():
    cache = ParserCache()
    started, release = asyncio.Event(), asyncio.Event()
    loaded = 0

    async def load():
        nonlocal loaded
        loaded += 1
        started.set()
        await release.wait()
        return Page((Comment("Author"),), next_position=0)

    first = asyncio.create_task(cache.get_comment_page(COMMENT_KEY, load=load))
    await started.wait()
    second = asyncio.create_task(cache.get_comment_page(COMMENT_KEY, load=load))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()

    assert (await second).next_position == 0
    assert (await cache.get_comment_page(COMMENT_KEY, load=load)).next_position == 0
    assert loaded == 1


@pytest.mark.asyncio
async def test_failed_load_can_retry_and_successful_empty_page_is_cached():
    cache = ParserCache()
    attempts = 0

    async def load():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError
        return Page((), total=0)

    with pytest.raises(TimeoutError):
        await cache.get_comment_page(COMMENT_KEY, load=load)
    assert await cache.get_comment_page(COMMENT_KEY, load=load) == Page((), total=0)
    assert await cache.get_comment_page(COMMENT_KEY, load=load) == Page((), total=0)
    assert attempts == 2


@pytest.mark.asyncio
async def test_platform_invalidation_clears_entries_and_blocks_stale_writes():
    cache = ParserCache()
    started, release = asyncio.Event(), asyncio.Event()
    other_key = replace(SEARCH_KEY, platform="other")
    searches = 0
    comments = 0

    async def search():
        nonlocal searches
        searches += 1
        return Page(())

    async def load_comments():
        nonlocal comments
        comments += 1
        return Page((Comment(str(comments)),), first_page_only=True)

    async def stale():
        started.set()
        await release.wait()
        return Post(PLATFORM, title="Old")

    async def fresh():
        return Post(PLATFORM, title="New")

    await cache.get_search_page(SEARCH_KEY, load=search)
    await cache.get_search_page(other_key, load=search)
    await cache.get_comment_page(COMMENT_KEY, load=load_comments)
    pending = asyncio.create_task(cache.get_post(POST_KEY, load=stale))
    await started.wait()
    cache.invalidate_platform(PLATFORM.name)

    assert (await cache.get_post(POST_KEY, load=fresh)).title == "New"
    release.set()
    assert (await pending).title == "Old"
    assert (await cache.get_post(POST_KEY, load=stale)).title == "New"
    await cache.get_search_page(SEARCH_KEY, load=search)
    await cache.get_search_page(other_key, load=search)
    page = await cache.get_comment_page(COMMENT_KEY, load=load_comments)
    assert page.first_page_only and page.next_position is None
    assert (searches, comments) == (3, 2)


@pytest.mark.asyncio
async def test_cache_close_cancels_outstanding_loads():
    cache = ParserCache()
    started = asyncio.Event()

    async def load():
        started.set()
        await asyncio.Future()

    pending = asyncio.create_task(cache.get_post(POST_KEY, load=load))
    await started.wait()
    cache.invalidate_platform(PLATFORM.name)
    await cache.aclose()

    with pytest.raises(asyncio.CancelledError):
        await pending
    with pytest.raises(RuntimeError, match="closed"):
        await cache.get_post(POST_KEY, load=load)


TRANSLATION_KEY = TranslationKey(
    provider="provider",
    target_language="简体中文",
    content_digest="digest",
)
TRANSLATION = Translation("你好", language_code="en")


@pytest.mark.asyncio
async def test_translation_cache_reuses_results_and_skips_failures():
    cache = TranslationCache()
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        return TRANSLATION

    assert await cache.get(TRANSLATION_KEY, load=load) == TRANSLATION
    assert await cache.get(TRANSLATION_KEY, load=load) == TRANSLATION
    assert calls == 1
    other = TranslationKey(
        provider="provider",
        target_language="English",
        content_digest="digest",
    )
    assert await cache.get(other, load=load) == TRANSLATION
    assert calls == 2

    failed_key = TranslationKey(
        provider="provider",
        target_language="简体中文",
        content_digest="failed",
    )

    async def fail():
        return None

    assert await cache.get(failed_key, load=fail) is None
    assert await cache.get(failed_key, load=load) == TRANSLATION
    await cache.aclose()


@pytest.mark.asyncio
async def test_translation_cache_coalesces_concurrent_loads_and_closes():
    cache = TranslationCache()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return TRANSLATION

    first = asyncio.create_task(cache.get(TRANSLATION_KEY, load=load))
    await started.wait()
    second = asyncio.create_task(cache.get(TRANSLATION_KEY, load=load))
    await asyncio.sleep(0.01)
    release.set()
    assert await asyncio.gather(first, second) == [TRANSLATION, TRANSLATION]
    assert calls == 1

    pending_key = TranslationKey(
        provider="provider",
        target_language="简体中文",
        content_digest="pending",
    )
    blocked = asyncio.Event()

    async def block():
        blocked.set()
        await asyncio.Future()

    pending = asyncio.create_task(cache.get(pending_key, load=block))
    await blocked.wait()
    await cache.aclose()
    with pytest.raises(asyncio.CancelledError):
        await pending
    with pytest.raises(RuntimeError, match="closed"):
        await cache.get(pending_key, load=load)


@pytest.mark.asyncio
async def test_translation_cache_shares_pending_keys_between_batch_and_single_requests():
    cache = TranslationCache()
    batch_key = TranslationKey(
        provider=TRANSLATION_KEY.provider,
        target_language=TRANSLATION_KEY.target_language,
        content_digest="new text",
    )
    single_started = asyncio.Event()
    batch_started = asyncio.Event()
    release = asyncio.Event()
    batch_translation = Translation("再见", language_code="en")

    async def load_single():
        single_started.set()
        await release.wait()
        return TRANSLATION

    def prepare(keys):
        assert keys == [batch_key]

        async def load_batch():
            batch_started.set()
            await release.wait()
            return {batch_key: batch_translation}

        return load_batch

    single = asyncio.create_task(cache.get(TRANSLATION_KEY, load=load_single))
    await single_started.wait()
    batch = asyncio.create_task(
        cache.get_many([TRANSLATION_KEY, batch_key], prepare_load=prepare)
    )
    await batch_started.wait()
    overlapping = asyncio.create_task(cache.get(batch_key, load=load_single))
    release.set()
    assert await single == TRANSLATION
    assert await overlapping == batch_translation
    assert await batch == {TRANSLATION_KEY: TRANSLATION, batch_key: batch_translation}
    await cache.aclose()
