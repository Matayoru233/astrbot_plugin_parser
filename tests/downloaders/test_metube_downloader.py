"""Verify the MeTube download lifecycle against a local HTTP service."""

import asyncio
import time

import pytest
from aiohttp import web

from data.plugins.astrbot_plugin_parser.core.downloaders import MetubeDownloader
from data.plugins.astrbot_plugin_parser.core.exception import (
    DownloadException,
    SizeLimitException,
    ZeroSizeException,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    ["success", "keep-history", "declared-size", "stream-size", "empty", "error"],
)
async def test_metube_download_lifecycle(
    make_parser_config, tmp_path, monkeypatch, outcome
):
    source_url = "https://example.invalid/watch?v=sample"
    remote_url = "https://example.invalid/normalized/sample"
    submitted = asyncio.Event()
    requests: list[tuple[str, object]] = []
    polls = 0

    async def add(request: web.Request) -> web.Response:
        requests.append(("add", await request.json()))
        submitted.set()
        return web.json_response({"status": "ok"})

    async def history(request: web.Request) -> web.Response:
        nonlocal polls
        await submitted.wait()
        polls += 1
        item = {"url": remote_url, "id": "sample", "timestamp": time.time() * 1000}
        if outcome == "error":
            return web.json_response(
                {"queue": [{**item, "status": "error", "msg": "failed"}]}
            )
        if polls == 1:
            return web.json_response({"pending": [item]})
        return web.json_response(
            {
                "done": [
                    {**item, "timestamp": 1, "filename": "stale.mp4"},
                    {
                        **item,
                        "filename": "sample clip.mp4",
                        "size": 10 if outcome == "declared-size" else 4,
                    },
                ]
            }
        )

    async def download(request: web.Request) -> web.StreamResponse:
        requests.append(("download", request.match_info["name"]))
        if outcome == "stream-size":
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(b"oversized")
            return response
        return web.Response(body=b"" if outcome == "empty" else b"clip")

    async def delete(request: web.Request) -> web.Response:
        requests.append(("delete", await request.json()))
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.router.add_post("/metube/add", add)
    app.router.add_get("/metube/history", history)
    app.router.add_get("/metube/download/{name}", download)
    app.router.add_post("/metube/delete", delete)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        config = make_parser_config("metube")
        config.max_size = 4
        monkeypatch.setattr(MetubeDownloader, "POLL_INTERVAL", 0)
        downloader = MetubeDownloader(
            config,
            base_url=f"http://127.0.0.1:{port}/metube/",
            wait_timeout=5,
            delete_after_fetch=outcome != "keep-history",
        )
        try:
            video = downloader.download(
                source_url, video_id="sample", file_name="cached.mp4"
            )
            assert not requests
            if outcome in {"success", "keep-history"}:
                path = await video.get_path()
                assert path == tmp_path / "cached.mp4"
                assert path.read_bytes() == b"clip"
                assert (
                    await downloader.download(
                        source_url, video_id="sample", file_name=path.name
                    ).get_path()
                    == path
                )
                assert list(tmp_path.iterdir()) == [path]
            else:
                exception = {
                    "declared-size": SizeLimitException,
                    "stream-size": SizeLimitException,
                    "empty": ZeroSizeException,
                    "error": DownloadException,
                }[outcome]
                with pytest.raises(exception):
                    await video.get_path()
                assert not list(tmp_path.iterdir())
        finally:
            await downloader.close()
    finally:
        await runner.cleanup()

    expected: list[tuple[str, object]] = [
        (
            "add",
            {
                "url": source_url,
                "download_type": "video",
                "quality": "720",
                "codec": "h264",
                "format": "mp4",
                "auto_start": True,
            },
        )
    ]
    if outcome not in {"declared-size", "error"}:
        expected.append(("download", "sample clip.mp4"))
    if outcome in {"success", "declared-size", "stream-size"}:
        expected.append(("delete", {"ids": [remote_url], "where": "done"}))
    if outcome in {"empty", "error"}:
        expected.extend(
            ("delete", {"ids": [url], "where": "queue"})
            for url in (remote_url, source_url)
        )
    assert requests == expected
