"""Exercise HTTP downloads against a local server."""

import asyncio
import socket
import ssl
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import (
    ClientConnectorCertificateError,
    ClientConnectorError,
    ClientRequest,
    web,
)
from aiohttp.client_reqrep import ConnectionKey
from aiohttp.resolver import DefaultResolver

from data.plugins.astrbot_plugin_parser.core.downloaders import (
    AiohttpDownloader,
    CurlCffiDownloader,
)
from data.plugins.astrbot_plugin_parser.core.exception import (
    DownloadException,
    RedirectException,
    SizeLimitException,
)


@pytest.mark.asyncio
async def test_trusted_download_rejects_redirect_outside_allowlist(
    monkeypatch, make_parser_config
):
    host = "media.example.invalid"
    config = make_parser_config("xiaoheihe")
    downloader = AiohttpDownloader(config, trusted_hosts=(host,))
    redirect = Mock(
        status=302,
        headers={"Location": "https://other.example.invalid/photo.jpg"},
        start=AsyncMock(),
        _raw_cookie_headers=(),
    )
    send = AsyncMock(return_value=redirect)
    monkeypatch.setattr(ClientRequest, "send", send)
    monkeypatch.setattr(
        downloader.client.connector, "connect", AsyncMock(return_value=Mock())
    )

    try:
        with pytest.raises(RedirectException):
            await downloader.download(f"https://{host}/photo.jpg")
        send.assert_awaited_once()
    finally:
        await downloader.close()


@pytest.mark.asyncio
async def test_trusted_download_rejects_non_public_dns(monkeypatch, make_parser_config):
    host = "media.example.invalid"

    async def resolve(_resolver, hostname, port, family):
        assert hostname == host
        return [
            {
                "hostname": hostname,
                "host": "127.0.0.1",
                "port": port,
                "family": socket.AF_INET,
                "proto": socket.IPPROTO_TCP,
                "flags": 0,
            },
        ]

    config = make_parser_config("xiaoheihe")
    config.network.download_retry_times = 0
    monkeypatch.setattr(DefaultResolver, "resolve", resolve)
    downloader = AiohttpDownloader(config, trusted_hosts=(host,))

    try:
        with pytest.raises(DownloadException) as exc_info:
            await downloader.download(f"https://{host}/photo.jpg")
        cause = exc_info.value.__cause__
        assert isinstance(cause, ClientConnectorError)
        assert "non-public address" in str(cause.os_error)
    finally:
        await downloader.close()


@pytest.mark.asyncio
async def test_stream_rotates_nodes_and_only_caches_complete_response(
    tmp_path, monkeypatch, make_parser_config
):
    requested = []

    async def respond(request):
        candidate = request.match_info["candidate"]
        requested.append(candidate)
        if candidate == "busy":
            return web.Response(status=429)
        if candidate == "partial":
            response = web.StreamResponse(headers={"Content-Length": "1024"})
            await response.prepare(request)
            await response.write(b"partial")
            request.transport.close()
            return response
        if candidate == "empty":
            return web.Response(body=b"")
        return web.Response(body=b"complete")

    app = web.Application()
    app.router.add_get("/{candidate}", respond)
    runner = web.AppRunner(app)
    await runner.setup()
    config = make_parser_config("bilibili")
    config.network.download_timeout = 3
    config.network.download_retry_times = 0
    downloader = AiohttpDownloader(config)
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        base = f"http://127.0.0.1:{port}"
        expired = "https://expired.bilivideo.com/video.m4s"
        get = downloader.client.get

        def request(url, **kwargs):
            assert kwargs.get("ssl", True) is True
            if url == expired:
                requested.append("expired")
                connection = ConnectionKey(
                    host="expired.bilivideo.com",
                    port=443,
                    is_ssl=True,
                    ssl=True,
                    proxy=None,
                    proxy_auth=None,
                    proxy_headers_hash=None,
                )
                error = ssl.SSLCertVerificationError(1, "certificate has expired")
                raise ClientConnectorCertificateError(connection, error)
            return get(url, **kwargs)

        monkeypatch.setattr(downloader.client, "get", request)
        path = await downloader.download(
            expired,
            file_name="video.mp4",
            backup_urls=tuple(
                f"{base}/{node}" for node in ("busy", "partial", "empty", "good")
            ),
        )

        assert requested == ["expired", "busy", "partial", "empty", "good"]
        assert path.read_bytes() == b"complete"
        assert list(tmp_path.iterdir()) == [path]

        with pytest.raises(DownloadException):
            await downloader.download(
                f"{base}/partial", file_name="failed.mp4", backup_urls=(f"{base}/busy",)
            )
        assert list(tmp_path.iterdir()) == [path]

        requested.clear()
        await downloader.download(
            f"{base}/good", file_name="healthy.mp4", backup_urls=(f"{base}/busy",)
        )
        assert requested == ["good"]
    finally:
        await downloader.close()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("head_available", [True, False], ids=["oversize", "fallback"])
async def test_dash_size_preflight(
    head_available, tmp_path, make_parser_config, monkeypatch
):
    downloaded = []

    async def respond(request):
        track = request.match_info["track"]
        if request.method == "GET":
            downloaded.append(track)
        if track == "primary" and not head_available:
            return web.Response(status=405 if request.method == "HEAD" else 404)
        return web.Response(body=track.encode().ljust(10))

    async def merge(v_path, a_path, output_path):
        output_path.write_bytes(v_path.read_bytes() + a_path.read_bytes())

    monkeypatch.setattr(
        "data.plugins.astrbot_plugin_parser.core.downloaders.aiohttp.merge_av", merge
    )
    app = web.Application()
    app.router.add_get("/{track}", respond)
    runner = web.AppRunner(app)
    await runner.setup()
    config = make_parser_config("bilibili")
    config.max_size = 15
    config.network.download_retry_times = 0
    downloader = AiohttpDownloader(config)
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        output = tmp_path / "merged.mp4"
        source = downloader.download_av_and_merge(
            f"{base}/primary",
            f"{base}/audio",
            output_path=output,
            video_backups=(f"{base}/mirror",),
            check_total_size=True,
        )
        assert not downloaded
        if head_available:
            with pytest.raises(SizeLimitException):
                await source.get_path()
            assert not downloaded and not output.exists()
        else:
            assert await source.get_path() == output
            assert output.read_bytes() == b"mirror    audio     "
            assert sorted(downloaded) == ["audio", "mirror", "primary"]
    finally:
        await downloader.close()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("downloader_type", [AiohttpDownloader, CurlCffiDownloader])
@pytest.mark.parametrize(
    ("resource", "body", "content_type", "default_suffix", "expected_suffix"),
    [
        pytest.param(
            "cover.image",
            b"\x89PNG\r\n\x1a\nimage data",
            "image/jpeg",
            ".jpg",
            ".png",
            id="image",
        ),
        pytest.param(
            "sound",
            b"RIFF\x20\x00\x00\x00WAVE",
            "audio/mpeg",
            ".mp3",
            ".wav",
            id="audio",
        ),
        pytest.param(
            "clip",
            b"\x00\x00\x00\x18ftypisom",
            "video/mp4",
            ".m4a",
            ".mp4",
            id="video-mime",
        ),
        pytest.param(
            "record.bin",
            b"\x00\x00\x00\x18ftypisom",
            "audio/mp4",
            ".mp4",
            ".m4a",
            id="audio-mime",
        ),
        pytest.param(
            "report", b"%PDF-1.7", "application/octet-stream", "", ".pdf", id="pdf"
        ),
        pytest.param(
            "archive", b"PK\x03\x04", "application/zip", "", ".zip", id="archive"
        ),
        pytest.param(
            "signed.mp4", b"opaque data", "image/png", ".jpg", ".mp4", id="url"
        ),
        pytest.param(
            "unknown.blob",
            b"opaque data",
            "application/octet-stream",
            ".dat",
            ".dat",
            id="default",
        ),
        pytest.param(
            "unknown.blob",
            b"opaque data",
            "application/octet-stream",
            "",
            "",
            id="no-suffix",
        ),
    ],
)
async def test_suffix_resolution_and_cache_reuse(
    tmp_path,
    make_parser_config,
    downloader_type,
    resource,
    body,
    content_type,
    default_suffix,
    expected_suffix,
):
    requests = 0

    async def respond(_request):
        nonlocal requests
        requests += 1
        return web.Response(body=body, content_type=content_type)

    app = web.Application()
    app.router.add_get(f"/{resource}", respond)
    runner = web.AppRunner(app)
    await runner.setup()
    config = make_parser_config("fanqie")
    downloader = downloader_type(config)
    other_downloader = AiohttpDownloader(config)
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        url = f"http://127.0.0.1:{port}/{resource}"
        first = downloader.download(url, default_suffix=default_suffix)
        second = other_downloader.download(url, default_suffix=default_suffix)
        assert first.url == second.url == url
        assert first.path is second.path is None
        assert requests == 0
        assert not list(tmp_path.iterdir())

        first_path, second_path = await asyncio.gather(
            first.get_path(), second.get_path()
        )
        assert first_path == second_path
        assert first_path.suffix == expected_suffix
        assert first_path.read_bytes() == body
        assert list(tmp_path.iterdir()) == [first_path]
        assert requests == 1

        raw_path = await downloader.download(url, file_name="explicit.bin")
        assert raw_path.name == "explicit.bin"
        assert raw_path.read_bytes() == body
    finally:
        await downloader.close()
        await other_downloader.close()
        await runner.cleanup()
