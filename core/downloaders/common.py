"""Provide deferred media sources and shared HTTP download logic."""

from asyncio import Lock, sleep, to_thread
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from functools import partial, wraps
from inspect import signature
from mimetypes import guess_type
from pathlib import Path
from typing import Any
from uuid import uuid4
from weakref import WeakValueDictionary

from astrbot.api import logger

from ..exception import (
    ContentUnavailableError,
    DownloadException,
    DownloadLimitException,
    HttpStatusError,
    SizeLimitException,
    ZeroSizeException,
)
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
    """
    if allow_sensitive:
        return dict(headers)
    return {
        name: value
        for name, value in headers.items()
        if name.lower() not in _SENSITIVE_HEADERS
    }


def defer_media(
    *,
    direct_url: bool = False,
    fallback_errors: tuple[type[Exception], ...] | None = None,
):
    """Wrap a download in a lazily loaded media source.

    Args:
        direct_url: Whether the download's `url` argument identifies the media
            resource directly.
        fallback_errors: Errors that allow trying backup URLs. None leaves candidate
            selection to the wrapped operation.

    Returns:
        A decorator for a download that returns a local path.
    """

    def decorate[**P](
        func: Callable[P, Coroutine[Any, Any, Path]],
    ) -> Callable[P, MediaSource]:
        download_signature = signature(func) if direct_url or fallback_errors else None

        @wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> MediaSource:
            load = partial(func, *args, **kwargs)
            if download_signature is None:
                return MediaSource(load)
            arguments = download_signature.bind(*args, **kwargs).arguments
            url = arguments["url"]
            backups = arguments.get("backup_urls", ())
            suggested_name = arguments.get("download_filename") or ""
            if fallback_errors and backups:

                async def load_with_backups() -> Path:
                    async def load_candidate(candidate: str) -> Path:
                        bound = download_signature.bind(*args, **kwargs)
                        bound.arguments["url"] = candidate
                        return await func(*bound.args, **bound.kwargs)

                    return await download_candidates(
                        url, backups, load_candidate, fallback_errors=fallback_errors
                    )

                load = load_with_backups
            return (
                MediaSource.from_url(url, load, filename=suggested_name)
                if direct_url
                else MediaSource(load, filename=suggested_name)
            )

        return wrapper

    return decorate


async def download_candidates[T](
    url: str,
    backup_urls: tuple[str, ...],
    download: Callable[[str], Awaitable[T]],
    *,
    retries: int = 0,
    retryable_errors: tuple[type[Exception], ...] = (),
    fallback_errors: tuple[type[Exception], ...] = (DownloadException,),
) -> T:
    """Try each candidate in order, then retry candidates with transient failures.

    Args:
        url: Preferred address.
        backup_urls: Alternate addresses for the same media.
        download: Operation that completes or cleans up one candidate.
        retries: Additional rounds for retryable failures.
        retryable_errors: Errors that allow switching and retrying the address.
        fallback_errors: Errors that allow switching to another address.

    Returns:
        The result from the first successful candidate.

    Raises:
        DownloadLimitException: No candidate succeeded and one exceeded a limit.
        Exception: The last candidate failure if no candidate succeeded.
    """
    remaining = dict.fromkeys((url, *backup_urls))
    last_error = None
    limit_error = None
    for attempt in range(max(0, retries) + 1):
        for candidate in tuple(remaining):
            try:
                return await download(candidate)
            except DownloadLimitException as exc:
                limit_error = exc
                remaining.pop(candidate)
            except ZeroSizeException as exc:
                last_error = exc
                remaining.pop(candidate)
            except retryable_errors as exc:
                last_error = exc
            except fallback_errors as exc:
                last_error = exc
                remaining.pop(candidate)
        if not remaining:
            break
        if attempt < retries:
            await sleep(1 + attempt)
    if limit_error is not None:
        raise limit_error
    assert last_error is not None
    raise last_error


@defer_media(direct_url=True)
async def download_http(
    url: str,
    cache_dir: Path,
    transfer: Callable[[str, Path], Awaitable[str | None]],
    *,
    file_name: str | None = None,
    download_filename: str = "",
    default_suffix: str = "",
    retries: int,
    retryable_errors: tuple[type[Exception], ...],
    max_size: int,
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
        max_size: Size limit for an existing cached file.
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
        if path.is_file() and 0 < path.stat().st_size <= max_size:
            if infer_suffix:
                resolved_path = cache_key.with_suffix(
                    detect_file_suffix(path) or default_suffix
                )
                if resolved_path != path:
                    return path.replace(resolved_path)
            return path
        if infer_suffix:
            for cached in sorted(cache_dir.glob(f"{cache_key.name}.*")):
                if cached.is_file() and 0 < cached.stat().st_size <= max_size:
                    return cached
            if cache_key.is_file() and 0 < cache_key.stat().st_size <= max_size:
                return cache_key

        async def cache_candidate(candidate: str) -> Path:
            partial_path = path.with_name(f".{uuid4().hex}.part")
            try:
                content_type = await transfer(candidate, partial_path)
                size = partial_path.stat().st_size
                if size == 0:
                    raise ZeroSizeException
                if size > max_size:
                    raise SizeLimitException
                final_path = path
                if infer_suffix:
                    suffix = detect_file_suffix(partial_path, content_type=content_type)
                    final_path = cache_key.with_suffix(suffix or default_suffix)
                return partial_path.replace(final_path)
            finally:
                if partial_path.exists():
                    try:
                        await to_thread(partial_path.unlink, missing_ok=True)
                    except OSError as exc:
                        logger.warning("Failed to remove %s: %s", partial_path, exc)

        try:
            return await download_candidates(
                url,
                backup_urls,
                cache_candidate,
                retries=retries,
                retryable_errors=retryable_errors,
                fallback_errors=(ContentUnavailableError, HttpStatusError),
            )
        except (ContentUnavailableError, HttpStatusError) as exc:
            raise DownloadException() from exc
        except retryable_errors as exc:
            raise DownloadException() from exc
