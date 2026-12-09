"""Download direct media URLs with curl_cffi."""

from asyncio import sleep, to_thread
from pathlib import Path
from uuid import uuid4

from curl_cffi import CurlECode, CurlError, CurlOpt
from curl_cffi.curl import CURL_WRITEFUNC_ERROR
from curl_cffi.requests import AsyncSession, BrowserTypeLiteral, Response

from astrbot.api import logger

from ..config import PluginConfig
from ..exception import DownloadException, SizeLimitException, ZeroSizeException
from ..models import MediaSource
from .common import defer_media, generate_file_name, sanitize_download_headers


class CurlCffiDownloader:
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
        # 与 aiohttp 下载器一致：默认头只服务于直链，不能夹带平台登录 Cookie。
        self.default_headers = sanitize_download_headers(headers)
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

    @defer_media(direct_url=True)
    async def streamd(
        self,
        url: str,
        *,
        file_name: str | None = None,
        headers: dict[str, str] | None = None,
        impersonate: BrowserTypeLiteral | None = None,
        allow_sensitive_headers: bool = False,
    ) -> Path:
        """Create a source that streams the URL to disk on demand.

        Args:
            url: Direct HTTP(S) media URL.
            file_name: Local file name, generated from the URL if omitted.
            headers: Request headers to use in place of the downloader defaults.
            impersonate: Browser profile to use in place of the session default.
            allow_sensitive_headers: Keep Cookie/Authorization headers. Disabled
                by default so media CDNs never receive platform credentials.

        Returns:
            Path to the downloaded file when the source is loaded.

        Raises:
            SizeLimitException: The response exceeds the configured size limit.
            ZeroSizeException: The response has no body.
            DownloadException: The request fails after the configured retries.
        """
        file_name = file_name or generate_file_name(url)
        file_path = self.cfg.temp_dir / file_name
        if file_path.exists():
            return file_path

        max_bytes = self.cfg.max_size
        request_headers = self.default_headers if headers is None else headers
        request_headers = sanitize_download_headers(
            request_headers, allow_sensitive=allow_sensitive_headers
        )
        partial_path = file_path.with_name(f".{uuid4().hex}.part")
        retries = self.cfg.network.download_retry_times
        for attempt in range(retries + 1):
            downloaded = 0
            write_error: OSError | SizeLimitException | None = None
            try:
                with partial_path.open("wb") as file:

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

                    await self.client.get(
                        url,
                        headers=request_headers,
                        impersonate=impersonate,
                        content_callback=write_chunk,
                    )
                if downloaded == 0:
                    raise ZeroSizeException

                partial_path.replace(file_path)
                return file_path
            except CurlError as exc:
                if write_error is not None:
                    raise write_error from exc
                if exc.code == CurlECode.FILESIZE_EXCEEDED:
                    raise SizeLimitException from exc
                if attempt == retries:
                    raise DownloadException() from exc
            finally:
                try:
                    await to_thread(partial_path.unlink, missing_ok=True)
                except OSError as exc:
                    logger.warning(f"Failed to remove {partial_path}: {exc}")
            await sleep(1 + attempt)
        raise DownloadException()

    def download_video(
        self,
        url: str,
        *,
        video_name: str | None = None,
        headers: dict[str, str] | None = None,
        impersonate: BrowserTypeLiteral | None = None,
    ) -> MediaSource:
        return self.streamd(
            url,
            file_name=video_name or generate_file_name(url, ".mp4"),
            headers=headers,
            impersonate=impersonate,
        )

    def download_audio(
        self,
        url: str,
        *,
        audio_name: str | None = None,
        headers: dict[str, str] | None = None,
        impersonate: BrowserTypeLiteral | None = None,
    ) -> MediaSource:
        return self.streamd(
            url,
            file_name=audio_name or generate_file_name(url, ".mp3"),
            headers=headers,
            impersonate=impersonate,
        )

    def download_file(
        self,
        url: str,
        *,
        file_name: str | None = None,
        headers: dict[str, str] | None = None,
        impersonate: BrowserTypeLiteral | None = None,
    ) -> MediaSource:
        return self.streamd(
            url,
            file_name=file_name or generate_file_name(url, ".zip"),
            headers=headers,
            impersonate=impersonate,
        )

    def download_img(
        self,
        url: str,
        *,
        img_name: str | None = None,
        headers: dict[str, str] | None = None,
        impersonate: BrowserTypeLiteral | None = None,
    ) -> MediaSource:
        return self.streamd(
            url,
            file_name=img_name or generate_file_name(url, ".jpg"),
            headers=headers,
            impersonate=impersonate,
        )
