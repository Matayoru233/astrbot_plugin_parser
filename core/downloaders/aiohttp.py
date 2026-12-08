"""Download media over HTTP and merge split streams."""

from asyncio import create_subprocess_exec, ensure_future, gather, sleep, to_thread
from asyncio.subprocess import PIPE
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import aiofiles
from aiohttp import ClientError, ClientResponseError, ClientSession, ClientTimeout
from tqdm.asyncio import tqdm

from astrbot.api import logger

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..exception import DownloadException, SizeLimitException, ZeroSizeException
from .common import defer_media, generate_file_name


async def _merge_av(*, v_path: Path, a_path: Path, output_path: Path) -> None:
    """Merge downloaded video and audio streams with FFmpeg.

    Args:
        v_path: Local file containing the video stream.
        a_path: Local file containing the audio stream.
        output_path: Destination for the merged file.

    Raises:
        RuntimeError: FFmpeg is unavailable or fails to merge the streams.
    """
    target_path = output_path
    if output_path in (v_path, a_path):
        output_path = output_path.with_name(
            f"{output_path.stem}_merged{output_path.suffix}"
        )
    logger.info(f"Merging {v_path.name} and {a_path.name} to {output_path.name}")

    try:
        process = await create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i",
            str(v_path),
            "-i",
            str(a_path),
            "-c",
            "copy",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            str(output_path),
            stdout=PIPE,
            stderr=PIPE,
        )
        _, stderr = await process.communicate()
    except FileNotFoundError as exc:
        raise RuntimeError("ffmpeg 未安装或无法找到可执行文件") from exc
    if process.returncode != 0:
        raise RuntimeError(f"ffmpeg 执行失败: {stderr.decode().strip()}")

    if output_path != target_path:
        await to_thread(output_path.replace, target_path)
    for path in (v_path, a_path):
        if path == target_path:
            continue
        try:
            await to_thread(path.unlink, missing_ok=True)
        except OSError as exc:
            logger.warning(f"Failed to remove {path}: {exc}")
    size_mb = target_path.stat().st_size / 1024 / 1024
    logger.info(f"Merged {target_path.name}, size: {size_mb:.2f} MB")


class AiohttpDownloader:
    """Stream media files using a reusable HTTP session.

    Args:
        config: Plugin configuration.
        headers: Default request headers, copied at construction.
        proxy: Proxy URL for the session, or None to connect directly.
    """

    def __init__(
        self,
        config: PluginConfig,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
    ) -> None:
        self.cfg = config
        self.max_size = self.cfg.rules.source_max_size
        self.default_headers = (COMMON_HEADER if headers is None else headers).copy()
        self.proxy = proxy or None
        self._client: ClientSession | None = None

    @property
    def client(self) -> ClientSession:
        """Return the HTTP session, creating it on first access."""
        if self._client is None:
            self._client = ClientSession(
                proxy=self.proxy,
                timeout=ClientTimeout(total=self.cfg.network.download_timeout),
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
        backup_urls: tuple[str, ...] = (),
    ) -> Path:
        """流式下载"""
        if not file_name:
            file_name = generate_file_name(url)
        file_path = self.cfg.temp_dir / file_name
        if file_path.exists():
            return file_path

        if headers is None:
            headers = self.default_headers
        candidates = (url, *backup_urls)
        retries = self.cfg.network.download_retry_times
        for attempt in range(retries + 1):
            for candidate in candidates:
                try:
                    await self._stream_once(candidate, file_path, headers)
                except (ClientError, TimeoutError, ZeroSizeException) as exc:
                    if not backup_urls:
                        if isinstance(exc, ZeroSizeException):
                            raise
                        if attempt == retries:
                            logger.exception(
                                f"下载失败 | url: {url}, file_path: {file_path}"
                            )
                            raise DownloadException("媒体下载失败") from exc
                        continue
                    reason = (
                        f"HTTP {exc.status}"
                        if isinstance(exc, ClientResponseError)
                        else type(exc).__name__
                    )
                    logger.warning(
                        f"媒体下载节点不可用 | host: {urlsplit(candidate).hostname}, error: {reason}"
                    )
                    continue
                if candidate != url:
                    logger.info(
                        f"媒体下载已切换备用节点 | host: {urlsplit(candidate).hostname}"
                    )
                return file_path
            if attempt < retries:
                await sleep(1 + attempt)
        raise DownloadException("媒体下载失败")

    async def _stream_once(
        self, url: str, file_path: Path, headers: dict[str, str]
    ) -> None:
        partial_path = file_path.with_name(f".{uuid4().hex}.part")
        try:
            async with self.client.get(
                url, headers=headers, allow_redirects=True
            ) as response:
                response.raise_for_status()
                content_length = response.content_length
                max_bytes = self.max_size * 1024 * 1024
                if content_length == 0:
                    raise ZeroSizeException
                if content_length and content_length > max_bytes:
                    raise SizeLimitException

                downloaded = 0
                with self.get_progress_bar(file_path.name, content_length) as bar:
                    async with aiofiles.open(partial_path, "wb") as file:
                        async for chunk in response.content.iter_chunked(1024 * 1024):
                            downloaded += len(chunk)
                            if downloaded > max_bytes:
                                raise SizeLimitException
                            await file.write(chunk)
                            bar.update(len(chunk))

                if downloaded == 0:
                    raise ZeroSizeException
                if content_length and downloaded < content_length:
                    raise ClientError(
                        f"HTTP payload incomplete {downloaded}/{content_length}"
                    )
            partial_path.replace(file_path)
        finally:
            try:
                await to_thread(partial_path.unlink, missing_ok=True)
            except OSError as exc:
                logger.warning(f"Failed to remove {partial_path}: {exc}")

    @staticmethod
    def get_progress_bar(desc: str, total: int | None = None) -> tqdm:
        """获取进度条 bar

        Args:
            desc (str): 描述
            total (int | None): 总大小. Defaults to None.

        Returns:
            tqdm: 进度条
        """
        return tqdm(
            total=total,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
            dynamic_ncols=True,
            colour="green",
            desc=desc,
        )

    @defer_media(direct_url=True)
    async def download_video(
        self,
        url: str,
        *,
        video_name: str | None = None,
        headers: dict[str, str] | None = None,
        backup_urls: tuple[str, ...] = (),
    ) -> Path:
        if video_name is None:
            video_name = generate_file_name(url, ".mp4")
        return await self.streamd(
            url, file_name=video_name, headers=headers, backup_urls=backup_urls
        )

    @defer_media(direct_url=True)
    async def download_audio(
        self,
        url: str,
        *,
        audio_name: str | None = None,
        headers: dict[str, str] | None = None,
        backup_urls: tuple[str, ...] = (),
    ) -> Path:
        if audio_name is None:
            audio_name = generate_file_name(url, ".mp3")
        return await self.streamd(
            url, file_name=audio_name, headers=headers, backup_urls=backup_urls
        )

    @defer_media(direct_url=True)
    async def download_file(
        self,
        url: str,
        *,
        file_name: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Path:
        if file_name is None:
            file_name = generate_file_name(url, ".zip")
        return await self.streamd(url, file_name=file_name, headers=headers)

    @defer_media(direct_url=True)
    async def download_img(
        self,
        url: str,
        *,
        img_name: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Path:
        if img_name is None:
            img_name = generate_file_name(url, ".jpg")
        return await self.streamd(url, file_name=img_name, headers=headers)

    async def download_imgs_without_raise(
        self,
        urls: list[str],
        *,
        headers: dict[str, str] | None = None,
    ) -> list[Path]:
        paths_or_errs = await gather(
            *[self.download_img(url, headers=headers) for url in urls],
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
    ) -> Path:
        """
        download video and audio file by url with stream and merge
        """
        video = ensure_future(
            self.download_video(v_url, headers=headers, backup_urls=video_backups)
        )
        audio = ensure_future(
            self.download_audio(a_url, headers=headers, backup_urls=audio_backups)
        )
        try:
            v_path, a_path = await gather(video, audio)
        finally:
            for task in (video, audio):
                if not task.done():
                    task.cancel()
            await gather(video, audio, return_exceptions=True)
        await _merge_av(v_path=v_path, a_path=a_path, output_path=output_path)
        return output_path
