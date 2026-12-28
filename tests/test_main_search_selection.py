"""Test numbered search replies and replacement commands."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.star.register.star_handler import get_handler_full_name
from astrbot.core.star.star_handler import star_handlers_registry
from astrbot.core.utils.session_waiter import FILTERS, USER_SESSIONS, SessionWaiter
from data.plugins.astrbot_plugin_parser import main as parser_main
from data.plugins.astrbot_plugin_parser.core.models import (
    Author,
    ImageContent,
    MediaSource,
    MediaUpdate,
    Platform,
    Post,
)
from data.plugins.astrbot_plugin_parser.core.renderer import SearchCandidateRenderer
from data.plugins.astrbot_plugin_parser.core.utils.selection import (
    SearchSelectionManager,
)


def make_event(text):
    message = AstrBotMessage()
    message.type = MessageType.GROUP_MESSAGE
    message.sender = MessageMember(user_id="sender", nickname="Sender")
    event = AstrMessageEvent(
        text,
        message,
        PlatformMetadata(id="test", name="test", description="Test"),
        "session",
    )
    event.is_at_or_wake_command = True
    return event


def test_search_command_aliases_include_standard_github_and_gitlab_case():
    for command, platform in (
        ("GitHub搜索", "github"),
        ("Github搜索", "github"),
        ("GitLab搜索", "gitlab"),
        ("Gitlab搜索", "gitlab"),
    ):
        assert parser_main.SEARCH_PLATFORM_BY_COMMAND[command] == platform


@pytest.fixture
def chat_search():
    plugin = parser_main.ParserPlugin.__new__(parser_main.ParserPlugin)
    candidate = Post(
        Platform("bilibili", "Bilibili"),
        contents=None,
        url="https://example.invalid/video/1",
    )
    plugin.cfg = SimpleNamespace(
        collection=SimpleNamespace(search_count=10),
        network=SimpleNamespace(common_timeout=5),
    )

    async def load_media(*, sources, timeout):
        for source in sources:
            yield MediaUpdate(source)

    plugin.service = SimpleNamespace(
        searchable_platforms=lambda: [candidate.platform],
        search_with_fallback=AsyncMock(return_value=[candidate]),
        load_media=load_media,
        parse_search_result=AsyncMock(return_value=candidate),
    )
    plugin.sender = SimpleNamespace(
        send_search_candidates=AsyncMock(return_value="menu"),
        send_post=AsyncMock(return_value=True),
    )
    recall = AsyncMock()
    plugin.search_selections = SearchSelectionManager(recall)
    plugin.search_renderer = SimpleNamespace(render=AsyncMock(return_value=b"preview"))
    return plugin, candidate, recall


async def search(plugin, event, keyword):
    return [result async for result in plugin.search_items(event, keyword)]


async def wait_for_registration(reply):
    async with asyncio.timeout(2):
        while True:
            for session_filter in FILTERS:
                session_id = session_filter.filter(reply)
                if session_id in USER_SESSIONS:
                    return session_id
            await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [True, False])
async def test_numbered_selection_claims_before_stopping_waiter(chat_search, sent):
    plugin, candidate, recall = chat_search
    event = make_event("找片 example")
    reply = make_event("1")
    parsing = asyncio.Event()
    finish_parsing = asyncio.Event()

    async def parse(result):
        parsing.set()
        await finish_parsing.wait()
        return result

    plugin.service.parse_search_result.side_effect = parse
    plugin.sender.send_post.return_value = sent
    async with asyncio.TaskGroup() as tasks:
        command = tasks.create_task(search(plugin, event, "example"))
        session_id = await wait_for_registration(reply)
        tasks.create_task(SessionWaiter.trigger(session_id, reply))
        async with asyncio.timeout(2):
            await parsing.wait()
            # The waiter has stopped even though parsing is still in progress.
            assert await command == []
            await SessionWaiter.trigger(session_id, reply)
        finish_parsing.set()

    plugin.service.parse_search_result.assert_awaited_once_with(candidate)
    plugin.sender.send_post.assert_awaited_once_with(reply, candidate)
    if sent:
        recall.assert_awaited_once_with(event, "menu")
    else:
        recall.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_sent", [True, False])
async def test_multi_selection_sends_distinct_choices_in_reply_order(
    chat_search, first_sent
):
    plugin, first, recall = chat_search
    second = Post(first.platform, url="https://example.invalid/video/2")
    third = Post(first.platform, url="https://example.invalid/video/3")
    plugin.service.search_with_fallback.return_value = [first, second, third]
    plugin.service.parse_search_result.side_effect = [third, first, second]
    plugin.sender.send_post.side_effect = [first_sent, True, True]
    event = make_event("找片 example")
    reply = make_event("3  1 03 2")

    async with asyncio.TaskGroup() as tasks:
        command = tasks.create_task(search(plugin, event, "example"))
        session_id = await wait_for_registration(reply)
        await SessionWaiter.trigger(session_id, reply)
        assert await command == []

    assert plugin.service.parse_search_result.await_args_list == [
        call(third),
        call(first),
        call(second),
    ]
    assert plugin.sender.send_post.await_args_list == [
        call(reply, third),
        call(reply, first),
        call(reply, second),
    ]
    if first_sent:
        recall.assert_awaited_once_with(event, "menu")
    else:
        recall.assert_not_awaited()


@pytest.mark.asyncio
async def test_page_reply_keeps_search_platform_and_selects_from_the_new_page(
    chat_search,
):
    plugin, first, recall = chat_search
    second = Post(
        first.platform, title="Second page", url="https://example.invalid/video/2"
    )
    plugin.service.search = AsyncMock(return_value=[second])
    original = make_event("找片 example")
    page_reply = make_event("页2")
    number_reply = make_event("1")

    async def send_menu(event, image):
        if event is original:
            return "page-one"
        recall.assert_not_awaited()
        return "page-two"

    plugin.sender.send_search_candidates.side_effect = send_menu

    async with asyncio.TaskGroup() as tasks:
        command = tasks.create_task(search(plugin, original, "example"))
        session_id = await wait_for_registration(page_reply)
        await SessionWaiter.trigger(session_id, page_reply)
        assert not command.done()
        assert page_reply.is_stopped()
        recall.assert_awaited_once_with(original, "page-one")
        await SessionWaiter.trigger(session_id, number_reply)
        assert await command == []

    plugin.service.search.assert_awaited_once_with(
        "bilibili", "example", page=2, count=10
    )
    plugin.service.parse_search_result.assert_awaited_once_with(second)
    assert recall.await_args_list == [
        call(original, "page-one"),
        call(original, "page-two"),
    ]


@pytest.mark.asyncio
async def test_numbered_selection_expires_without_recalling_menu(chat_search):
    plugin, _, recall = chat_search
    reply = make_event("1")
    async with asyncio.TaskGroup() as tasks:
        command = tasks.create_task(
            search(plugin, make_event("找片 example"), "example")
        )
        session_id = await wait_for_registration(reply)
        controller = USER_SESSIONS[session_id].session_controller
        assert controller.timeout == 120
        controller.keep(0.001, reset_timeout=True)
        async with asyncio.timeout(2):
            assert await command == []

    assert session_id not in USER_SESSIONS
    await SessionWaiter.trigger(session_id, reply)
    plugin.service.parse_search_result.assert_not_awaited()
    recall.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("alias", "platform_name"),
    [
        ("B站搜索", "bilibili"),
        ("b站搜索", "bilibili"),
        ("老福特搜索", "lofter"),
        ("贴吧搜索", "tieba"),
        ("YouTube搜索", "youtube"),
        ("youtube搜索", "youtube"),
        ("V2EX搜索", "v2ex"),
        ("v2ex搜索", "v2ex"),
        ("今日头条搜索", "toutiao"),
    ],
)
async def test_search_alias_replaces_the_numbered_selection(
    chat_search, alias, platform_name
):
    plugin, candidate, recall = chat_search
    candidate.platform = Platform(platform_name, alias.removesuffix("搜索"))
    plugin.service.search_with_fallback.side_effect = [[candidate], []]
    handler_name = get_handler_full_name(plugin.search_items)
    (command_filter,) = star_handlers_registry.get_handler_by_full_name(
        handler_name
    ).event_filters
    original = make_event("找片 上一次搜索")
    replacement = make_event(f"{alias}\t多词  关键词")
    assert command_filter.filter(replacement, {})
    params = replacement.get_extra("parsed_params")

    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(search(plugin, original, "上一次搜索"))
        session_id = await wait_for_registration(make_event("1"))
        assert all(
            session_filter.filter(replacement) != session_id
            for session_filter in FILTERS
        )
        assert len(await search(plugin, replacement, params["search_term"])) == 1
        async with asyncio.timeout(2):
            assert await first == []

    assert session_id not in USER_SESSIONS
    plugin.service.search_with_fallback.assert_awaited_with(
        "多词 关键词", platform_name=platform_name, count=10
    )
    recall.assert_awaited_once_with(original, "menu")


@pytest.mark.asyncio
async def test_new_search_sends_candidates_before_recalling_previous_menu(chat_search):
    plugin, _, recall = chat_search
    original = make_event("找片 original")
    replacement = make_event("找片 replacement")
    reply = make_event("1")

    async def send_menu(event, image):
        if event is original:
            return "first-menu"
        recall.assert_not_awaited()
        return "second-menu"

    plugin.sender.send_search_candidates.side_effect = send_menu
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(search(plugin, original, "original"))
        old_session = await wait_for_registration(reply)
        second = tasks.create_task(search(plugin, replacement, "replacement"))
        await first
        new_session = await wait_for_registration(reply)
        assert new_session != old_session
        recall.assert_awaited_once_with(original, "first-menu")
        await SessionWaiter.trigger(new_session, reply)
        await second
    assert recall.await_args_list == [
        call(original, "first-menu"),
        call(replacement, "second-menu"),
    ]


@pytest.mark.asyncio
async def test_replacement_recalls_a_menu_sent_after_the_new_search(chat_search):
    plugin, candidate, recall = chat_search
    plugin.service.search_with_fallback.side_effect = [[candidate], []]
    sending = asyncio.Event()
    finish_sending = asyncio.Event()

    async def send_menu(*_):
        sending.set()
        await finish_sending.wait()
        return "late-menu"

    plugin.sender.send_search_candidates.side_effect = send_menu
    original = make_event("找片 original")
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(search(plugin, original, "original"))
        async with asyncio.timeout(2):
            await sending.wait()
            await search(plugin, make_event("找片 replacement"), "replacement")
        finish_sending.set()

    recall.assert_awaited_once_with(original, "late-menu")


@pytest.mark.asyncio
async def test_replacement_discards_detail_that_is_still_parsing(chat_search):
    plugin, candidate, recall = chat_search
    second = Post(candidate.platform, url="https://example.invalid/video/2")
    plugin.service.search_with_fallback.side_effect = [[candidate, second], []]
    parsing = asyncio.Event()
    finish_parsing = asyncio.Event()

    async def parse(result):
        parsing.set()
        await finish_parsing.wait()
        return result

    plugin.service.parse_search_result.side_effect = parse
    original = make_event("找片 original")
    reply = make_event("1 2")
    async with asyncio.TaskGroup() as tasks:
        first = tasks.create_task(search(plugin, original, "original"))
        session_id = await wait_for_registration(reply)
        tasks.create_task(SessionWaiter.trigger(session_id, reply))
        async with asyncio.timeout(2):
            await parsing.wait()
            await first
            await search(plugin, make_event("找片 replacement"), "replacement")
        finish_parsing.set()

    plugin.service.parse_search_result.assert_awaited_once_with(candidate)
    plugin.sender.send_post.assert_not_awaited()
    recall.assert_awaited_once_with(original, "menu")


@pytest.mark.asyncio
@pytest.mark.parametrize("render_fails", [False, True], ids=["image", "text-fallback"])
async def test_chat_search_limits_display_selection_and_cover_loading(
    tmp_path, render_fails
):
    plugin = parser_main.ParserPlugin.__new__(parser_main.ParserPlugin)
    plugin.cfg = SimpleNamespace(
        collection=SimpleNamespace(search_count=3),
        network=SimpleNamespace(common_timeout=5),
    )
    video_cover = tmp_path / "video.png"
    video_source = MediaSource.from_path(video_cover)
    author_avatar = tmp_path / "avatar.png"
    avatar_source = MediaSource.from_path(author_avatar)
    video = Post(
        Platform("bilibili", "Bilibili"),
        contents=None,
        source_id="1",
        title="Video",
        url="https://example.invalid/1",
        author=Author("Author", avatar=avatar_source),
        duration=201,
        view_count=1200,
        like_count=34,
        cover=ImageContent(video_source),
    )
    article_cover = tmp_path / "article.png"
    article_source = MediaSource.from_path(article_cover)
    article = Post(
        Platform("bilibili", "Bilibili"),
        contents=None,
        source_id="2",
        title="Map<T>",
        url="https://example.invalid/2",
        summary="Actual summary",
        duration=60,
        cover=ImageContent(article_source),
    )
    missing_source = MediaSource.from_path(tmp_path / "missing.png")
    candidates = [
        video,
        Post(
            Platform("bilibili", "Bilibili"),
            contents=None,
            source_id="3",
            title="Missing cover",
            cover=ImageContent(missing_source),
        ),
        article,
        Post(
            Platform("bilibili", "Bilibili"),
            contents=None,
            source_id="4",
            title="Outside the display limit",
            cover=ImageContent(MediaSource.from_path(tmp_path / "unused.png")),
        ),
    ]

    async def load_covers():
        yield MediaUpdate(article_source, path=article_cover)
        yield MediaUpdate(avatar_source, path=author_avatar)
        yield MediaUpdate(missing_source, error=FileNotFoundError())
        yield MediaUpdate(video_source, path=video_cover)

    load_media = Mock(return_value=load_covers())
    plugin.service = SimpleNamespace(
        searchable_platforms=lambda: [Platform("bilibili", "B站")],
        search_with_fallback=AsyncMock(return_value=candidates),
        load_media=load_media,
    )
    plugin.search_selections = SearchSelectionManager(AsyncMock())
    plugin.search_selections.wait = AsyncMock()
    plugin.sender = SimpleNamespace(
        send_search_candidates=AsyncMock(return_value="menu"),
    )
    render = AsyncMock(
        return_value=b"preview",
        side_effect=RuntimeError("Rendering failed") if render_fails else None,
    )
    plugin.search_renderer = SearchCandidateRenderer(plugin.cfg)
    plugin.search_renderer.render = render
    event = Mock(
        unified_msg_origin="session",
        get_sender_id=Mock(return_value="sender"),
        get_message_str=Mock(return_value="找片 example"),
        plain_result=Mock(side_effect=lambda text: text),
    )

    messages = [message async for message in plugin.search_items(event, "example")]

    plugin.service.search_with_fallback.assert_awaited_once_with(
        "example", platform_name="", count=3
    )
    load_media.assert_called_once()
    assert load_media.call_args.kwargs["timeout"] == 5
    assert list(load_media.call_args.kwargs["sources"]) == [
        video_source,
        avatar_source,
        missing_source,
        article_source,
    ]
    displayed = dict(enumerate(candidates[:3], 1))
    assert len(candidates) == 4
    render.assert_awaited_once_with(
        displayed,
        thumbnails={
            video_source: video_cover,
            article_source: article_cover,
            avatar_source: author_avatar,
        },
        keyword="example",
    )
    if render_fails:
        assert messages == [
            "搜索结果 · 第 1 页\n"
            "回复序号选择，发送「页2」等翻页\n"
            "1. Video\n   Author · 3:21 · 1,200 次播放 · 34 个赞\n"
            "2. Missing cover\n"
            "3. Map<T>\n   Actual summary · 1:00"
        ]
        plugin.sender.send_search_candidates.assert_not_awaited()
    else:
        assert messages == []
        plugin.sender.send_search_candidates.assert_awaited_once_with(event, b"preview")
    plugin.search_selections.wait.assert_awaited_once()
    selection = plugin.search_selections.wait.await_args.args[0]
    assert selection.candidates == displayed
    assert not selection.candidates_for(
        Mock(
            unified_msg_origin="session",
            get_sender_id=event.get_sender_id,
            message_str="4",
        )
    )
