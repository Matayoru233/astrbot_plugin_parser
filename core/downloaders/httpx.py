"""Download direct media URLs with HTTPX."""

from asyncio import timeout
from functools import partial
from pathlib import Path

import aiofiles
import httpx

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..exception import ContentUnavailableError, SizeLimitException
from ..models import MediaSource
from .base import BaseDownloader
from .common import download_http, sanitize_download_headers


class HttpxDownloader(BaseDownloader):
    """Stream direct media through a reusable HTTPX client.

    Args:
        config: Plugin configuration for storage, limits, and retries.
        headers: Default request headers, copied at construction.
        proxy: Explicit proxy URL, or None to connect directly.
    """

    def __init__(
        self,
        config: PluginConfig,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
    ) -> None:
        self.cfg = config
        # Account credentials must never travel with a media request.
        self.default_headers = sanitize_download_headers(
            COMMON_HEADER if headers is None else headers
        )
        self.proxy = proxy or None
        self._client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        """Return the HTTP client, creating it on first access."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                proxy=self.proxy,
                follow_redirects=True,
                timeout=self.cfg.network.download_timeout,
                trust_env=False,
            )
        return self._client

    async def close(self) -> None:
        """Close the client if it was opened."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def download(
        self,
        url: str,
        *,
        file_name: str | None = None,
        default_suffix: str = "",
        headers: dict[str, str] | None = None,
        backup_urls: tuple[str, ...] = (),
        allow_sensitive: bool = False,
    ) -> MediaSource:
        """Create a deferred HTTP(S) media download.

        Args:
            url: Preferred direct media URL.
            file_name: Cache filename, generated from the URL when omitted.
            default_suffix: Extension to use when format information is unavailable.
            headers: Request headers that replace the downloader defaults.
            backup_urls: Alternate URLs for the same media in preference order.
            allow_sensitive: Keep credential headers such as Cookie/Authorization
                when explicitly required by a platform media endpoint.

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
            default_suffix=default_suffix,
            retries=self.cfg.network.download_retry_times,
            retryable_errors=(httpx.HTTPError, TimeoutError),
            max_size=self.cfg.max_size,
            backup_urls=backup_urls,
        )

    async def _download_once(
        self, url: str, path: Path, *, headers: dict[str, str]
    ) -> str | None:
        try:
            media_url = httpx.URL(url)
        except httpx.InvalidURL as exc:
            raise ContentUnavailableError("Invalid media URL") from exc

        async with (
            timeout(self.cfg.network.download_timeout),
            self.client.stream("GET", media_url, headers=headers) as response,
        ):
            if response.status_code in {404, 410}:
                raise ContentUnavailableError("Media URL is unavailable")
            response.raise_for_status()

            max_size = self.cfg.max_size
            length = response.headers.get("Content-Length", "")
            encoding = response.headers.get("Content-Encoding", "identity").lower()
            if encoding == "identity" and length.isdecimal() and int(length) > max_size:
                raise SizeLimitException

            downloaded = 0
            async with aiofiles.open(path, "wb") as output:
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    downloaded += len(chunk)
                    if downloaded > max_size:
                        raise SizeLimitException
                    await output.write(chunk)
            return response.headers.get("Content-Type")
