"""Download media over HTTP using aiohttp."""

import socket
from asyncio import ensure_future, gather, timeout
from functools import partial
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import aiofiles
from aiohttp import (
    AddrInfoType,
    ClientError,
    ClientHandlerType,
    ClientRequest,
    ClientResponse,
    ClientSession,
    ClientTimeout,
    TCPConnector,
)
from tqdm.asyncio import tqdm
from yarl import URL

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..exception import (
    ContentUnavailableError,
    HttpStatusError,
    RedirectException,
    SizeLimitException,
    ZeroSizeException,
)
from ..models import MediaSource
from ..utils.media_files import generate_file_name
from ..utils.transcode import merge_av
from ..utils.url import is_trusted_https_url
from .base import BaseDownloader
from .common import (
    defer_media,
    download_candidates,
    download_http,
    sanitize_download_headers,
)

_RETRYABLE_4XX = frozenset({408, 425, 429})
"""4xx statuses that can change on a retry: timeout, too early, rate limited."""
_UNSET = object()
"""Sentinel for a request that should use the session's default proxy."""


class AiohttpDownloader(BaseDownloader):
    """Stream media files using a reusable aiohttp session.

    Args:
        config: Plugin configuration for storage, limits, and retries.
        headers: Default request headers.
        proxy: Proxy URL, or None to connect directly.
        timeout: Override for callers that manage a separate download deadline.
        trusted_hosts: HTTPS hosts allowed for media requests and redirects.
            Direct connections also require public addresses. A configured proxy
            resolves media hosts on behalf of the downloader.
        preserve_url_encoding: Keep the supplied encoding of pre-encoded URLs.
    """

    def __init__(
        self,
        config: PluginConfig,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        timeout: ClientTimeout | None = None,
        trusted_hosts: tuple[str, ...] = (),
        preserve_url_encoding: bool = False,
        direct_fallback: bool = False,
    ) -> None:
        self.cfg = config
        # Account credentials must never travel with a media request.
        self.default_headers = sanitize_download_headers(
            COMMON_HEADER if headers is None else headers
        )
        self.proxy = proxy or None
        self._trusted_hosts = trusted_hosts
        self._preserve_url_encoding = preserve_url_encoding
        self.direct_fallback = direct_fallback
        self._timeout = (
            timeout
            if timeout is not None
            else ClientTimeout(total=config.network.download_timeout)
        )
        self._client: ClientSession | None = None

    @property
    def client(self) -> ClientSession:
        """Return the HTTP session, creating it on first access."""
        if self._client is None:
            self._client = ClientSession(
                proxy=self.proxy,
                timeout=self._timeout,
                connector=TCPConnector(socket_factory=self._public_socket)
                if self._trusted_hosts and self.proxy is None
                else None,
                middlewares=(self._check_media_host,) if self._trusted_hosts else (),
            )
        return self._client

    @staticmethod
    def _public_socket(addr_info: AddrInfoType) -> socket.socket:
        family, kind, protocol, _, address = addr_info
        ip = ip_address(address[0])
        if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise OSError("Media host resolved to a non-public address")
        return socket.socket(family, kind, protocol)

    async def _check_media_host(
        self, request: ClientRequest, handler: ClientHandlerType
    ) -> ClientResponse:
        if request.url.raw_host not in self._trusted_hosts or not is_trusted_https_url(
            str(request.url), self._trusted_hosts
        ):
            raise RedirectException()
        return await handler(request)

    async def close(self) -> None:
        """Close the session if a download opened it."""
        if self._client is not None:
            await self._client.close()
            self._client = None

    def download(
        self,
        url: str,
        *,
        file_name: str | None = None,
        download_filename: str = "",
        default_suffix: str = "",
        headers: dict[str, str] | None = None,
        backup_urls: tuple[str, ...] = (),
        retries: int | None = None,
        allow_sensitive: bool = False,
    ) -> MediaSource:
        """Create a deferred download for a direct media URL.

        Args:
            url: Primary media URL.
            file_name: Cache filename, generated from the URL when omitted.
            download_filename: Suggested filename exposed to chat/WebUI attachments.
            default_suffix: Extension to use when other format information is unavailable.
            headers: Request headers that replace downloader defaults.
            backup_urls: Alternate URLs in preference order.
            retries: Retry limit, defaulting to the configured network limit.
            allow_sensitive: Keep Cookie and Authorization from ``headers``.

        Returns:
            The media source for the cached file.
        """
        request_headers = (
            self.default_headers
            if headers is None
            else sanitize_download_headers(headers, allow_sensitive=allow_sensitive)
        )
        return download_http(
            url,
            self.cfg.temp_dir,
            partial(self._download_once, headers=request_headers),
            file_name=file_name,
            download_filename=download_filename,
            default_suffix=default_suffix,
            retries=self.cfg.network.download_retry_times
            if retries is None
            else retries,
            retryable_errors=(ClientError, TimeoutError),
            max_size=self.cfg.max_size,
            backup_urls=backup_urls,
        )

    async def _download_once(
        self,
        url: str,
        path: Path,
        *,
        headers: dict[str, str],
        max_size: int | None = None,
    ) -> str | None:
        """Stream one response to the temporary path supplied by the cache.

        Args:
            url: The media URL to fetch.
            path: The temporary file to write.
            headers: HTTP request headers.
            max_size: Optional smaller byte limit for a combined download.

        Returns:
            The Content-Type of the downloaded response, if supplied.

        Raises:
            ClientError: The HTTP response is unsuccessful or incomplete.
            ContentUnavailableError: The server reports that the media is unavailable.
            SizeLimitException: The decoded body exceeds the configured size.
            ZeroSizeException: The server declares an empty response.
        """

        request_url = URL(url, encoded=True) if self._preserve_url_encoding else url
        can_fallback = bool(self.proxy and self.direct_fallback)
        attempts: tuple[Any, ...] = (_UNSET, "") if can_fallback else (_UNSET,)
        last_error: ClientError | TimeoutError | None = None
        for proxy in attempts:
            try:
                return await self._stream(
                    request_url,
                    path,
                    headers=headers,
                    max_size=max_size,
                    proxy=proxy,
                )
            except (ClientError, TimeoutError) as exc:
                last_error = exc
        raise last_error or ClientError("媒体下载失败")

    async def _stream(
        self,
        request_url: Any,
        path: Path,
        *,
        headers: dict[str, str],
        max_size: int | None,
        proxy: Any,
    ) -> str | None:
        kwargs: dict[str, Any] = {"headers": headers, "allow_redirects": True}
        if proxy is not _UNSET:
            kwargs["proxy"] = proxy
        async with self.client.get(request_url, **kwargs) as response:
            if response.status in {404, 410}:
                raise ContentUnavailableError("Media URL is unavailable")
            if 400 <= response.status < 500 and response.status not in _RETRYABLE_4XX:
                raise HttpStatusError(response.status, response.reason or "")
            response.raise_for_status()
            content_length = (
                response.content_length
                if response.headers.get("Content-Encoding", "identity").lower()
                == "identity"
                else None
            )
            max_bytes = self.cfg.max_size if max_size is None else max_size
            if content_length == 0:
                raise ZeroSizeException
            if content_length and content_length > max_bytes:
                raise SizeLimitException

            downloaded = 0
            with tqdm(
                total=content_length,
                unit="B",
                unit_scale=True,
                unit_divisor=1024,
                dynamic_ncols=True,
                colour="green",
            ) as bar:
                async with aiofiles.open(path, "wb") as file:
                    async for chunk in response.content.iter_chunked(1024 * 1024):
                        downloaded += len(chunk)
                        if downloaded > max_bytes:
                            raise SizeLimitException
                        await file.write(chunk)
                        bar.update(len(chunk))

            if content_length and downloaded < content_length:
                raise ClientError(
                    f"HTTP payload incomplete {downloaded}/{content_length}"
                )
            return response.headers.get("Content-Type")

    async def download_imgs_without_raise(
        self,
        urls: list[str],
        *,
        headers: dict[str, str] | None = None,
    ) -> list[Path]:
        paths_or_errs = await gather(
            *(
                self.download(url, default_suffix=".jpg", headers=headers)
                for url in urls
            ),
            return_exceptions=True,
        )
        return [p for p in paths_or_errs if isinstance(p, Path)]

    @defer_media()
    async def download_av_and_merge(
        self,
        v_url: str,
        a_url: str,
        *,
        output_path: Path,
        headers: dict[str, str] | None = None,
        video_backups: tuple[str, ...] = (),
        audio_backups: tuple[str, ...] = (),
        check_total_size: bool = False,
    ) -> Path:
        """Download and merge separate video and audio streams.

        Args:
            v_url: Primary video URL.
            a_url: Primary audio URL.
            output_path: Destination for the merged media.
            headers: Request headers for both streams.
            video_backups: Alternate URLs for the video stream.
            audio_backups: Alternate URLs for the audio stream.
            check_total_size: Enforce the combined limit across both input tracks.

        Returns:
            Path to the merged media.
        """
        request_headers = self.default_headers if headers is None else headers
        if check_total_size:

            async def probe(url: str) -> int:
                try:
                    async with (
                        timeout(3),
                        self.client.head(
                            url,
                            headers={**request_headers, "Accept-Encoding": "identity"},
                            allow_redirects=True,
                        ) as response,
                    ):
                        if (
                            response.status == 200
                            and response.headers.get(
                                "Content-Encoding", "identity"
                            ).lower()
                            == "identity"
                            and response.content_length
                        ):
                            return response.content_length
                except (ClientError, TimeoutError):
                    pass
                return 0

            video_size, audio_size = await gather(probe(v_url), probe(a_url))
            if video_size + audio_size > self.cfg.max_size:
                video_sizes, audio_sizes = await gather(
                    gather(*(probe(url) for url in video_backups)),
                    gather(*(probe(url) for url in audio_backups)),
                )
                if (
                    min((video_size, *video_sizes)) + min((audio_size, *audio_sizes))
                    > self.cfg.max_size
                ):
                    raise SizeLimitException

        # Stage the tracks per merge so cleanup never removes another caller's input.
        with TemporaryDirectory(dir=self.cfg.temp_dir) as directory:
            staging_dir = Path(Path(directory).name)
            video_name = generate_file_name(v_url, ".mp4")
            audio_name = generate_file_name(a_url, ".mp3")
            if check_total_size:

                async def download_pair(candidate: str) -> tuple[Path, Path]:
                    candidate_name = generate_file_name(candidate, ".mp4")
                    video_path = await self.download(
                        candidate,
                        file_name=str(staging_dir / f"video-{candidate_name}"),
                        headers=headers,
                    )
                    remaining = self.cfg.max_size - video_path.stat().st_size
                    if remaining <= 0:
                        raise SizeLimitException
                    audio_path = await download_http(
                        a_url,
                        self.cfg.temp_dir,
                        partial(
                            self._download_once,
                            headers=request_headers,
                            max_size=remaining,
                        ),
                        file_name=str(staging_dir / f"audio-{audio_name}"),
                        backup_urls=audio_backups,
                        retries=self.cfg.network.download_retry_times,
                        retryable_errors=(ClientError, TimeoutError),
                        max_size=remaining,
                    )
                    return video_path, audio_path

                v_path, a_path = await download_candidates(
                    v_url, video_backups, download_pair
                )
            else:
                video = ensure_future(
                    self.download(
                        v_url,
                        file_name=str(staging_dir / f"video-{video_name}"),
                        headers=headers,
                        backup_urls=video_backups,
                    )
                )
                audio = ensure_future(
                    self.download(
                        a_url,
                        file_name=str(staging_dir / f"audio-{audio_name}"),
                        headers=headers,
                        backup_urls=audio_backups,
                    )
                )
                try:
                    v_path, a_path = await gather(video, audio)
                finally:
                    for task in (video, audio):
                        if not task.done():
                            task.cancel()
                    await gather(video, audio, return_exceptions=True)
            await merge_av(v_path=v_path, a_path=a_path, output_path=output_path)
        return output_path
