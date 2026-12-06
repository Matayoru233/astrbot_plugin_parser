"""Download media through a MeTube service."""

import asyncio
import time
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote
from uuid import uuid4
from weakref import WeakValueDictionary

import aiofiles
from aiohttp import ClientError, ClientSession, ClientTimeout

from astrbot.api import logger

from ..config import PluginConfig
from ..exception import DownloadException, SizeLimitException, ZeroSizeException
from .common import defer_media, generate_file_name


class MetubeDownloader:
    """Submit video jobs to MeTube and fetch their completed files.

    Args:
        config: Plugin configuration for storage and size limits.
        base_url: MeTube service URL, including any reverse proxy prefix.
        wait_timeout: Total time in seconds for submission, waiting, and retrieval.
        delete_after_fetch: Whether to delete the remote record after retrieval.
    """

    POLL_INTERVAL: ClassVar[float] = 3.0

    def __init__(
        self,
        config: PluginConfig,
        *,
        base_url: str,
        wait_timeout: int = 600,
        delete_after_fetch: bool = True,
    ) -> None:
        self.cfg = config
        self.base_url = base_url.rstrip("/")
        self.wait_timeout = wait_timeout
        self.delete_after_fetch = delete_after_fetch
        self._client: ClientSession | None = None
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @property
    def client(self) -> ClientSession:
        """Return the HTTP session, creating it on first access."""
        if self._client is None or self._client.closed:
            self._client = ClientSession(timeout=ClientTimeout(total=None))
        return self._client

    async def close(self) -> None:
        """Close the MeTube session if it was opened."""
        if self._client is not None:
            await self._client.close()
            self._client = None

    @defer_media()
    async def download_video(
        self,
        url: str,
        *,
        video_id: str | None = None,
        canonical_url: str | None = None,
        file_name: str | None = None,
        quality: str = "720",
        codec: str = "h264",
        format: str = "mp4",
    ) -> Path:
        """Load a completed MeTube video on demand.

        Args:
            url: Video page URL to submit.
            video_id: Optional service job ID used to match history entries.
            canonical_url: Optional URL alias used to match and cancel the job.
            file_name: Local cache file name, generated if omitted.
            quality: MeTube quality setting for this job.
            codec: Preferred video codec.
            format: Output format requested from MeTube.

        Returns:
            Local path to the completed video.

        Raises:
            DownloadException: The remote job or file transfer failed.
            SizeLimitException: The video exceeds the configured size limit.
        """
        urls = (
            (url, canonical_url) if canonical_url and canonical_url != url else (url,)
        )
        key = video_id or canonical_url or url
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        async with lock:
            if file_name and (cached := self.cfg.temp_dir / file_name).is_file():
                return cached

            payload = {
                "url": url,
                "download_type": "video",
                "quality": quality,
                "codec": codec,
                "format": format,
                "auto_start": True,
            }
            # MeTube can spend time extracting metadata before /add responds.
            submitted_at = time.time()
            add_task = asyncio.create_task(
                self._request_json("POST", "/add", json=payload)
            )
            finished: dict[str, Any] | None = None
            try:
                async with asyncio.timeout(self.wait_timeout):
                    finished = await self._wait_finished(
                        urls, video_id, add_task, submitted_at
                    )
                    size = finished.get("size")
                    if isinstance(size, (int, float)) and size > self.cfg.max_size:
                        raise SizeLimitException
                    filename = finished.get("filename")
                    if not filename:
                        raise DownloadException("Metube 未返回下载文件名")
                    file_url = f"{self.base_url}/download/{quote(str(filename))}"
                    path = await self._fetch_file(
                        file_url, file_name or generate_file_name(file_url, ".mp4")
                    )
            except SizeLimitException:
                if finished and (download_id := finished.get("url")):
                    await self._delete_download(download_id, "done")
                raise
            except (
                ClientError,
                DownloadException,
                TimeoutError,
                asyncio.CancelledError,
            ) as exc:
                logger.warning(f"[metube] Download failed for {url}: {exc}")
                await self._cancel_download(urls, video_id)
                if isinstance(exc, TimeoutError):
                    raise DownloadException(
                        f"等待 Metube 下载超时({self.wait_timeout}秒)"
                    ) from exc
                if isinstance(exc, ClientError):
                    raise DownloadException(f"Metube 服务异常: {exc}") from exc
                raise
            finally:
                if not add_task.done():
                    add_task.cancel()
                await asyncio.gather(add_task, return_exceptions=True)

            if self.delete_after_fetch and (download_id := finished.get("url")):
                await self._delete_download(download_id, "done")
            return path

    async def _request_json(
        self, method: str, path: str, **kwargs: Any
    ) -> dict[str, Any]:
        async with self.client.request(
            method, f"{self.base_url}{path}", **kwargs
        ) as response:
            if response.status >= 400:
                detail = (await response.text())[:200]
                raise ClientError(f"HTTP {response.status} {response.reason} {detail}")
            try:
                payload = await response.json(content_type=None)
            except ValueError as exc:
                raise ClientError(f"Invalid JSON from MeTube {path}") from exc
            if not isinstance(payload, dict):
                raise ClientError(f"Unexpected payload from MeTube {path}")
            return payload

    @staticmethod
    def _is_target(
        entry: dict[str, Any], urls: tuple[str, ...], video_id: str | None
    ) -> bool:
        return entry.get("url") in urls or (
            video_id is not None and entry.get("id") == video_id
        )

    @staticmethod
    def _normalize_ts(timestamp: object) -> float:
        """Convert MeTube timestamps in seconds, milliseconds, or nanoseconds."""
        try:
            seconds = float(str(timestamp))
        except ValueError:
            return 0.0
        if seconds > 1e17:
            seconds /= 1e9
        elif seconds > 1e11:
            seconds /= 1e3
        return seconds

    async def _wait_finished(
        self,
        urls: tuple[str, ...],
        video_id: str | None,
        add_task: asyncio.Task[dict[str, Any]],
        submitted_at: float,
    ) -> dict[str, Any]:
        while True:
            add_ok = add_task.done()
            if add_ok:
                added = add_task.result()
                if added.get("status") != "ok":
                    raise DownloadException(
                        f"Metube 添加任务失败: {added.get('msg') or added}"
                    )

            history = await self._request_json("GET", "/history")
            current = next(
                (
                    item
                    for group in ("queue", "pending")
                    for item in history.get(group) or []
                    if self._is_target(item, urls, video_id)
                ),
                None,
            )
            if current is not None:
                if current.get("status") == "error":
                    raise DownloadException(
                        f"Metube 下载失败: {current.get('msg') or current.get('error') or '未知错误'}"
                    )
            else:
                # Only the done queue represents completion of post-processing.
                entry = next(
                    (
                        item
                        for item in history.get("done") or []
                        if self._is_target(item, urls, video_id)
                        and self._normalize_ts(item.get("timestamp"))
                        >= submitted_at - 60
                    ),
                    None,
                )
                if entry is not None:
                    if entry.get("status") == "error":
                        raise DownloadException(
                            f"Metube 下载失败: {entry.get('msg') or entry.get('error') or '未知错误'}"
                        )
                    if entry.get("filename"):
                        return entry
                elif add_ok:
                    raise DownloadException("Metube 任务不存在或已被删除")
            await asyncio.sleep(self.POLL_INTERVAL)

    async def _cancel_download(
        self, urls: tuple[str, ...], video_id: str | None
    ) -> None:
        """Cancel the identified remote job or preempt submission by URL."""
        try:
            async with asyncio.timeout(15):
                history = await self._request_json("GET", "/history")
        except (ClientError, TimeoutError):
            history = {}
        entries = [
            entry
            for group in ("done", "queue", "pending")
            for entry in history.get(group) or []
            if self._is_target(entry, urls, video_id)
        ]
        latest = max(
            entries,
            key=lambda entry: self._normalize_ts(entry.get("timestamp")),
            default=None,
        )
        # MeTube keys deletion and pre-cancellation by URL.
        remote_url = latest.get("url") if latest else None
        for url in dict.fromkeys((remote_url, *urls)):
            if url:
                await self._delete_download(url, "queue")

    async def _delete_download(self, download_id: str, where: str) -> None:
        """Attempt to delete the remote record within a short timeout."""
        try:
            async with asyncio.timeout(15):
                await self._request_json(
                    "POST", "/delete", json={"ids": [download_id], "where": where}
                )
        except (ClientError, TimeoutError) as exc:
            logger.warning(f"[metube] Failed to delete {download_id}: {exc}")

    async def _fetch_file(self, file_url: str, file_name: str) -> Path:
        path = self.cfg.temp_dir / file_name
        if path.is_file():
            return path
        partial_path = path.with_name(f".{uuid4().hex}.part")
        size = 0
        try:
            async with self.client.get(file_url) as response:
                if response.status >= 400:
                    raise DownloadException(
                        f"取回失败: HTTP {response.status} {response.reason}"
                    )
                if (
                    response.content_length
                    and response.content_length > self.cfg.max_size
                ):
                    raise SizeLimitException
                async with aiofiles.open(partial_path, "wb") as file:
                    async for chunk in response.content.iter_chunked(1024 * 1024):
                        size += len(chunk)
                        if size > self.cfg.max_size:
                            raise SizeLimitException
                        await file.write(chunk)
            if size == 0:
                raise ZeroSizeException
            partial_path.replace(path)
        except ClientError as exc:
            raise DownloadException(f"从 Metube 取回视频失败: {exc}") from exc
        except OSError as exc:
            raise DownloadException(f"写入缓存文件失败: {exc}") from exc
        finally:
            try:
                await asyncio.to_thread(partial_path.unlink, missing_ok=True)
            except OSError as exc:
                logger.warning(f"Failed to remove {partial_path}: {exc}")
        return path
