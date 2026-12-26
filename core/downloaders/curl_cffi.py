"""Download direct media URLs with curl_cffi."""

from functools import partial
from pathlib import Path

from curl_cffi import CurlECode, CurlError, CurlOpt
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi.requests import AsyncSession, BrowserTypeLiteral, RequestsError, Response

from ..config import PluginConfig
from ..exception import ContentUnavailableError, SizeLimitException
from ..models import MediaSource
from .base import BaseDownloader
from .common import download_http, sanitize_download_headers


class CurlCffiDownloader(BaseDownloader):
    """Stream direct media through a reusable curl_cffi session.

    Args:
        config: Plugin configuration for storage, limits, and retries.
        headers: Default request headers. The browser profile supplies defaults
            for headers omitted here.
        proxy: Proxy URL, or None to connect directly.
        impersonate: Browser profile to use for requests.
    """

    def __init__(
        self,
        config: PluginConfig,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        impersonate: BrowserTypeLiteral = "chrome",
    ) -> None:
        self.cfg = config
        # Account credentials must never travel with a media request.
        self.default_headers = (
            sanitize_download_headers(headers) if headers is not None else None
        )
        self.proxy = proxy or None
        self.impersonate: BrowserTypeLiteral = impersonate
        self._client: AsyncSession[Response] | None = None

    @property
    def client(self) -> AsyncSession[Response]:
        """Return the HTTP session, creating it on first access."""
        if self._client is None:
            curl_options = {
                CurlOpt.PROTOCOLS_STR: "http,https",
                CurlOpt.REDIR_PROTOCOLS_STR: "http,https",
                CurlOpt.MAXFILESIZE_LARGE: self.cfg.max_size,
                CurlOpt.FAILONERROR: 1,
            }
            if self.proxy is None:
                curl_options[CurlOpt.PROXY] = ""
            self._client = AsyncSession(
                proxy=self.proxy,
                timeout=self.cfg.network.download_timeout,
                impersonate=self.impersonate,
                curl_options=curl_options,
            )
        return self._client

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
        default_suffix: str = "",
        headers: dict[str, str] | None = None,
        impersonate: BrowserTypeLiteral | None = None,
        backup_urls: tuple[str, ...] = (),
        allow_sensitive: bool = False,
    ) -> MediaSource:
        """Create a source that streams the URL to disk on demand.

        Args:
            url: Direct HTTP(S) media URL.
            file_name: Local file name, generated from the URL if omitted.
            default_suffix: Extension to use when other format information is unavailable.
            headers: Request headers to use in place of the downloader defaults.
            impersonate: Browser profile to use in place of the session default.
            backup_urls: Alternate media URLs in preference order.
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
            partial(
                self._download_once, headers=request_headers, impersonate=impersonate
            ),
            file_name=file_name,
            default_suffix=default_suffix,
            retries=self.cfg.network.download_retry_times,
            retryable_errors=(CurlError, TimeoutError),
            max_size=self.cfg.max_size,
            backup_urls=backup_urls,
        )

    async def _download_once(
        self,
        url: str,
        path: Path,
        *,
        headers: dict[str, str] | None,
        impersonate: BrowserTypeLiteral | None,
    ) -> str | None:
        """Write one response through libcurl's synchronous write callback.

        Args:
            url: Media URL to fetch.
            path: Temporary path supplied by the cache.
            headers: Request headers, or None to use browser defaults.
            impersonate: Browser profile override for the request.

        Returns:
            The Content-Type of the downloaded response, if supplied.

        Raises:
            SizeLimitException: The response exceeds the configured size limit.
            OSError: The temporary file cannot be written.
            CurlError: The HTTP transfer fails.
        """
        downloaded = 0
        write_error: OSError | SizeLimitException | None = None
        max_bytes = self.cfg.max_size
        with path.open("wb") as file:

            def write_chunk(chunk: bytes) -> int:
                nonlocal downloaded, write_error
                if downloaded + len(chunk) > max_bytes:
                    write_error = SizeLimitException()
                    return CURL_WRITEFUNC_ERROR
                try:
                    written = file.write(chunk)
                except OSError as exc:
                    write_error = exc
                    return CURL_WRITEFUNC_ERROR
                downloaded += written
                return written

            try:
                response = await self.client.get(
                    url,
                    headers=headers,
                    impersonate=impersonate,
                    content_callback=write_chunk,
                )
            except CurlError as exc:
                if write_error is not None:
                    raise write_error from exc
                if exc.code == CurlECode.FILESIZE_EXCEEDED:
                    raise SizeLimitException from exc
                if (
                    isinstance(exc, RequestsError)
                    and exc.response is not None
                    and exc.response.status_code in {404, 410}
                ):
                    raise ContentUnavailableError("Media URL is unavailable") from exc
                raise
        return response.headers.get("Content-Type")
