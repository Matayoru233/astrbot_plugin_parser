"""Provide deferred media sources and shared HTTP download logic."""

from asyncio import Lock, sleep, to_thread
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from functools import partial, wraps
from inspect import signature
from mimetypes import guess_type
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import WeakValueDictionary

from astrbot.api import logger

from ..exception import DownloadException, HttpStatusError, ZeroSizeException
from ..models import MediaSource
from ..utils.media_files import detect_file_suffix, generate_file_name

_cache_locks: WeakValueDictionary[Path, Lock] = WeakValueDictionary()

_SENSITIVE_HEADERS = frozenset(
    {"cookie", "set-cookie", "authorization", "proxy-authorization"}
)


def sanitize_download_headers(
    headers: Mapping[str, str], *, allow_sensitive: bool = False
) -> dict[str, str]:
    """Strip account credentials before a header set is used for media.

    A media host never needs the account session, and a third-party host that
    receives a Cookie or Authorization header can replay it. Callers that talk to
    a platform API rather than a media host can pass ``allow_sensitive=True``.

    Args:
        headers: Headers to copy.
        allow_sensitive: Keep Cookie and Authorization headers.

    Returns:
        A new dict without the credential headers.
    """
    if allow_sensitive:
        return dict(headers)
    return {
        name: value
        for name, value in headers.items()
        if name.lower() not in _SENSITIVE_HEADERS
    }


def defer_media(*, direct_url: bool = False):
    """Wrap a download in a lazily loaded media source.

    Args:
        direct_url: Whether the download's `url` argument identifies the media
            resource directly.

    Returns:
        A decorator for a download that returns a local path.
    """

    def decorate[**P](
        func: Callable[P, Coroutine[Any, Any, Path]],
    ) -> Callable[P, MediaSource]:
        download_signature = signature(func) if direct_url else None

        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> MediaSource:
            load = partial(func, *args, **kwargs)
            if download_signature is None:
                return MediaSource(load)
            url = download_signature.bind(*args, **kwargs).arguments["url"]
            return MediaSource.from_url(url, load)

        return wrapper

    return decorate


@defer_media(direct_url=True)
async def download_http(
    url: str,
    cache_dir: Path,
    transfer: Callable[[str, Path], Awaitable[str | None]],
    *,
    file_name: str | None = None,
    default_suffix: str = "",
    retries: int,
    retryable_errors: tuple[type[Exception], ...],
    backup_urls: tuple[str, ...] = (),
) -> Path:
    """Load a direct URL into the cache through one HTTP transport.

    Args:
        url: Primary media URL.
        cache_dir: Directory containing the local cache.
        transfer: Write one response to a temporary file and return its Content-Type.
        file_name: Explicit filename, if provided by the caller.
        default_suffix: Extension to use when other format information is unavailable.
        retries: Number of retry rounds after the first attempt.
        retryable_errors: Transport errors that allow a retry or mirror fallback.
        backup_urls: Alternate media URLs in preference order.

    Returns:
        The complete cached media file.

    Raises:
        DownloadException: All transfer attempts failed.
    """
    path = cache_dir / (file_name or generate_file_name(url))
    mime, encoding = guess_type(path.name)
    infer_suffix = (
        not file_name
        and encoding is None
        and mime in (None, "application/octet-stream", "binary/octet-stream")
    )
    cache_key = path if file_name else path.with_suffix("")
    lock = _cache_locks.get(cache_key)
    if lock is None:
        lock = _cache_locks[cache_key] = Lock()
    async with lock:
        if path.is_file():
            if infer_suffix:
                resolved_path = cache_key.with_suffix(
                    detect_file_suffix(path) or default_suffix
                )
                if resolved_path != path:
                    return path.replace(resolved_path)
            return path
        if infer_suffix:
            for cached in sorted(cache_dir.glob(f"{cache_key.name}.*")):
                if cached.is_file():
                    return cached
            if cache_key.is_file():
                return cache_key

        last_error = None
        for attempt in range(retries + 1):
            # Only an error raised in this round may stop the remaining rounds.
            round_error: Exception | None = None
            for candidate in (url, *backup_urls):
                partial_path = path.with_name(f".{uuid4().hex}.part")
                try:
                    content_type = await transfer(candidate, partial_path)
                    if partial_path.stat().st_size == 0:
                        raise ZeroSizeException
                    final_path = path
                    if infer_suffix:
                        suffix = detect_file_suffix(
                            partial_path, content_type=content_type
                        )
                        final_path = cache_key.with_suffix(suffix or default_suffix)
                    return partial_path.replace(final_path)
                except ZeroSizeException as exc:
                    if not backup_urls:
                        raise
                    round_error = last_error = exc
                except HttpStatusError as exc:
                    # The URL was rejected; try the mirrors in this round and do not
                    # repeat the same rejected request in later rounds.
                    round_error = last_error = exc
                except retryable_errors as exc:
                    round_error = last_error = exc
                finally:
                    if partial_path.exists():
                        try:
                            await to_thread(partial_path.unlink, missing_ok=True)
                        except OSError as exc:
                            logger.warning(f"Failed to remove {partial_path}: {exc}")
                if backup_urls:
                    logger.warning(
                        "Media URL failed | host: %s, error: %s",
                        urlsplit(candidate).hostname,
                        type(last_error).__name__,
                    )
            if isinstance(round_error, HttpStatusError):
                break
            if attempt < retries:
                await sleep(1 + attempt)
        raise DownloadException("媒体下载失败") from last_error
