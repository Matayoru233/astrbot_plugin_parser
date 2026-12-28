"""Track duplicates within each chat session."""

import time
from collections.abc import Generator
from contextlib import contextmanager

from ..config import PluginConfig


class Debouncer:
    """Track recently seen links and resources per session."""

    def __init__(self, config: PluginConfig):
        self.interval = config.rules.debounce_interval
        self._cache: dict[str, dict[str, float]] = {}  # {session: {key: ts}}
        self._active: set[tuple[str, str]] = set()

    @contextmanager
    def claim(self, session: str, key: str) -> Generator[bool, None, None]:
        """Reserve a link or resource for the duration of the operation.

        Args:
            session: Unified message origin that identifies the chat session.
            key: Namespaced link or resource identifier.

        Yields:
            Whether the key is available for processing.
        """
        if self.interval <= 0:
            yield True
            return

        claim = (session, key)
        bucket = self._cache.get(session, {})
        expire = time.monotonic() - self.interval
        for cached_key, timestamp in list(bucket.items()):
            if timestamp < expire:
                del bucket[cached_key]

        if claim in self._active or key in bucket:
            yield False
            return

        self._active.add(claim)
        try:
            yield True
        finally:
            self._active.remove(claim)

    def record(self, session: str, *keys: str) -> None:
        """Start the deduplication window for successfully processed keys.

        Args:
            session: Unified message origin that identifies the chat session.
            keys: Namespaced identifiers to record with the same timestamp.
        """
        if self.interval > 0:
            now = time.monotonic()
            self._cache.setdefault(session, {}).update(dict.fromkeys(keys, now))

    def forget(self, session: str, *keys: str) -> None:
        """Remove previously recorded keys so a failed delivery can retry."""
        bucket = self._cache.get(session)
        if not bucket:
            return
        for key in keys:
            bucket.pop(key, None)
        if not bucket:
            self._cache.pop(session, None)
