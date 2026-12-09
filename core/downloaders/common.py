"""Provide shared helpers for media downloads."""

from collections.abc import Callable, Coroutine
from functools import partial, wraps
from hashlib import md5
from inspect import signature
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..models import MediaSource


_SENSITIVE_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization"})


def sanitize_download_headers(
    headers: dict[str, str] | None,
    *,
    allow_sensitive: bool = False,
) -> dict[str, str] | None:
    """Remove credentials that must not be forwarded to media hosts.

    Platform parsers build their request headers with login cookies so they can
    call the platform API. Media is usually served from a CDN on a different
    host, so forwarding that same ``Cookie`` header leaks account credentials to
    third parties. Direct downloads therefore strip sensitive headers unless a
    caller explicitly opts in.
    """
    if headers is None or allow_sensitive:
        return headers
    return {
        name: value
        for name, value in headers.items()
        if name.lower() not in _SENSITIVE_HEADERS
    }


def generate_file_name(url: str, default_suffix: str = "") -> str:
    """Generate a stable file name for a download.

    Args:
        url: Resource URL, including any query parameters.
        default_suffix: File suffix to use when the URL path has none.

    Returns:
        The hashed URL followed by the selected suffix.
    """
    suffix = Path(urlparse(url).path).suffix or default_suffix
    url_hash = md5(url.encode()).hexdigest()[:16]
    return f"{url_hash}{suffix}"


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
