"""音乐链路集成单测：纯音频发送、音质降级提醒、缓存跳过待选 Post、WebUI 音质选择。"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.api.star import Context
from astrbot.core.message.components import File, Plain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from data.plugins.astrbot_plugin_parser.core.cache import ParserCache, PostKey
from data.plugins.astrbot_plugin_parser.core.models import (
    AudioContent,
    MediaSource,
    Platform,
    Post,
)
from data.plugins.astrbot_plugin_parser.core.renderer import PostCardRenderer
from data.plugins.astrbot_plugin_parser.core.sender import MessageSender
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.web_controller import WebController
from data.plugins.astrbot_plugin_parser.tests.test_web_controller import bind_request


@pytest.mark.asyncio
async def test_audio_only_sends_file_and_notice_without_card(
    make_parser_config, tmp_path: Path
):
    cfg = make_parser_config("qqmusic")
    service = ParserService(cfg)
    renderer = Mock(spec=PostCardRenderer, render_card=AsyncMock())
    sender = MessageSender(cfg, service, renderer)

    audio_file = tmp_path / "track.mp3"
    audio_file.write_bytes(b"ID3test")
    source = MediaSource.from_path(audio_file, filename="晴天 - 周杰伦.mp3")
    post = Post(
        Platform("qqmusic", "QQ音乐"),
        title="晴天",
        contents=[AudioContent(source, duration=269)],
        extra={
            "audio_only": True,
            "send_notice": "音质「无损 FLAC」不可用，已按可用的最高档「高品质 320k」发送",
        },
    )

    sent_chains: list[list] = []

    def chain_result(chain):
        return SimpleNamespace(chain=list(chain))

    async def fake_send(result):
        sent_chains.append(result.chain)

    event = Mock(
        spec=AstrMessageEvent,
        unified_msg_origin="group:1",
        chain_result=chain_result,
        send=AsyncMock(side_effect=fake_send),
    )
    event.get_platform_name.return_value = "aiocqhttp"

    ok = await sender.send_post(event, post)
    assert ok is True
    renderer.render_card.assert_not_awaited()
    assert len(sent_chains) == 2
    assert isinstance(sent_chains[0][0], Plain)
    assert "高品质 320k" in sent_chains[0][0].text
    assert isinstance(sent_chains[1][0], File)
    assert sent_chains[1][0].name == "晴天 - 周杰伦.mp3"


@pytest.mark.asyncio
async def test_cache_skips_deepcopy_and_storage_when_should_store_false():
    cache = ParserCache()
    calls = 0

    # 闭包捕获不可 deepcopy 的对象，模拟带 ClientSession 的 parser 实例
    class _Unpicklable:
        def __deepcopy__(self, memo):
            raise TypeError("cannot deepcopy ClientSession")

    holder = _Unpicklable()

    async def factory():
        nonlocal calls
        calls += 1

        async def rebuild(q):
            return holder

        return Post(
            Platform("ncm", "网易云音乐"),
            title="Song",
            extra={"quality_prompt": {"rebuild": rebuild}},
        )

    key = PostKey(platform="ncm", access_scope="public", content_type="song", source_id="1")
    first = await cache.get_post(
        key,
        load=factory,
        should_store=lambda post: "quality_prompt" not in (post.extra or {}),
    )
    second = await cache.get_post(
        key,
        load=factory,
        should_store=lambda post: "quality_prompt" not in (post.extra or {}),
    )
    assert calls == 2
    assert "quality_prompt" in first.extra
    assert "quality_prompt" in second.extra


@pytest.mark.asyncio
async def test_web_controller_resolves_quality_prompt_and_returns_options(
    make_parser_config, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cfg = make_parser_config("ncm")
    cfg._plugin_name = "astrbot_plugin_parser"
    service = ParserService(cfg)
    controller = WebController(Mock(spec=Context), cfg, service)

    audio_file = tmp_path / "song.flac"
    audio_file.write_bytes(b"fLaC")
    platform = Platform("ncm", "网易云音乐")
    rebuilt_with: list[str] = []

    async def rebuild(quality: str) -> Post:
        rebuilt_with.append(quality)
        return Post(
            platform,
            title="Song",
            contents=[
                AudioContent(
                    MediaSource.from_path(audio_file, filename=f"Song-{quality}.flac")
                )
            ],
            extra={"audio_only": True},
        )

    prompt_post = Post(
        platform,
        title="Song",
        extra={
            "quality_prompt": {
                "title": "Song - Singer",
                "options": [("128", "标准 128k"), ("320", "高品质 320k"), ("flac", "无损 FLAC")],
                "default": "320",
                "rebuild": rebuild,
            }
        },
    )
    monkeypatch.setattr(service, "parse_url", AsyncMock(return_value=prompt_post))
    monkeypatch.setattr(service, "enabled_platforms", lambda: [platform])

    with bind_request({"text": "https://music.163.com/song?id=1", "quality": "flac"}):
        resp = await controller.parse()
    assert resp.status_code == 200
    job_id = json.loads(bytes(resp.body))["id"]
    await controller.jobs[job_id].task

    assert rebuilt_with == ["flac"]
    with bind_request(query=f"id={job_id}"):
        res = await controller.result()
    payload = json.loads(bytes(res.body))
    assert payload["status"] == "done"
    assert payload["result"]["quality"] == {
        "options": [
            {"key": "128", "label": "标准 128k"},
            {"key": "320", "label": "高品质 320k"},
            {"key": "flac", "label": "无损 FLAC"},
        ],
        "selected": "flac",
    }
