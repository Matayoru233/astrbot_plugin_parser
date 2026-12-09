"""Track duplicates within each chat session."""

import time

from ..config import PluginConfig


class Debouncer:
    """Track recently seen links and resources per session."""

    def __init__(self, config: PluginConfig):
        self.cfg = config
        self.interval = self.cfg.rules.debounce_interval
        self._cache: dict[str, dict[str, float]] = {}  # {session: {key: ts}}

    def _hit(self, session: str, key: str, *, record: bool = True) -> bool:
        if self.interval <= 0:
            return False

        now = time.time()
        bucket = self._cache.setdefault(session, {})

        expire = now - self.interval
        for k, ts in list(bucket.items()):
            if ts < expire:
                bucket.pop(k, None)

        if key in bucket:
            return True

        if record:
            bucket[key] = now
        return False

    def seen_link(self, session: str, link: str) -> bool:
        """Check whether the link was already parsed, without recording it."""
        return self._hit(session, f"link:{link}", record=False)

    def record_link(self, session: str, link: str) -> None:
        """Record a link only after parsing succeeded."""
        self._hit(session, f"link:{link}")

    def hit_link(self, session: str, link: str) -> bool:
        """Check and record a link for deduplication.

        Args:
            session: Unified message origin that identifies the chat session.
            link: Matched link text to check for duplicates.

        Returns:
            True if the link was already recorded within the debounce interval.
        """
        return self._hit(session, f"link:{link}")

    def hit_resource(self, session: str, resource_id: str) -> bool:
        """Check and record a parsed resource for deduplication.

        Args:
            session: Unified message origin that identifies the chat session.
            resource_id: Identifier of the parsed resource to check for duplicates.

        Returns:
            True if the resource was already recorded within the debounce interval.
        """
        return self._hit(session, f"res:{resource_id}")
