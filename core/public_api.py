"""Expose a stable API for plugins that integrate with the media parser."""

from typing import Any

from astrbot.api.event import AstrMessageEvent

from .models import ParseResult
from .sender import MessageSender
from .service import ParserService


class ParserApi:
    """Expose versioned media search and parsing operations."""

    version = 1

    def __init__(self, service: ParserService, sender: MessageSender):
        self.service = service
        self.sender = sender

    def searchable_platforms(self) -> list[dict[str, str]]:
        """Return enabled platforms that support media search.

        Returns:
            Platform identifiers and display names.
        """
        return [
            {"name": platform.name, "display_name": platform.display_name}
            for platform in self.service.searchable_platforms()
        ]

    async def search(
        self,
        query: str,
        *,
        platform: str = "",
        page: int = 1,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search media and return serializable candidate payloads.

        Args:
            query: Search phrase.
            platform: Exclusive platform identifier, or empty to use configured
                platform-order fallback.
            page: One-based result page.
            limit: Maximum results requested from the selected platform.

        Returns:
            Search results containing platform identifiers and media metadata.

        Raises:
            ValueError: If the requested platform is unavailable.
        """
        batch = await self.search_detailed(
            query, platform=platform, page=page, limit=limit
        )
        return batch["results"]

    async def search_detailed(
        self,
        query: str,
        *,
        platform: str = "",
        page: int = 1,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search media and return candidates with platform fallback metadata.

        Args:
            query: Search phrase.
            platform: Exclusive platform identifier, or empty to use configured
                platform-order fallback.
            page: One-based result page.
            limit: Maximum results requested from the selected platform.

        Returns:
            Matching platform, attempted platforms, and serializable candidates.
        """
        batch = await self.service.search_batch(
            query,
            platform_name=platform,
            page=page,
            count=limit,
        )
        return {
            "platform": batch.platform,
            "attempted_platforms": batch.attempted_platforms,
            "results": [result.to_dict() for result in batch.results],
        }

    async def parse(self, url: str, *, platform: str = "") -> ParseResult:
        """Parse a media URL into the parser's normalized result model.

        Args:
            url: Media URL or parser-supported identifier.
            platform: Optional exclusive parser identifier.

        Returns:
            Parsed metadata and media sources.
        """
        return await self.service.parse_url(url, platform_name=platform or None)

    async def send_result(self, event: AstrMessageEvent, result: ParseResult) -> bool:
        """Send a parsed result to the event's conversation.

        Args:
            event: Message event receiving the parsed media.
            result: Result returned by :meth:`parse`.

        Returns:
            Whether the sender delivered the result.
        """
        return await self.sender.send_parse_result(event, result)

    async def parse_and_send(
        self,
        event: AstrMessageEvent,
        url: str,
        *,
        platform: str = "",
    ) -> bool:
        """Parse a media URL and send the result to the event's conversation.

        Args:
            event: Message event receiving the parsed media.
            url: Media URL or parser-supported identifier.
            platform: Optional exclusive parser identifier.

        Returns:
            Whether the sender delivered the result.
        """
        result = await self.parse(url, platform=platform)
        return await self.send_result(event, result)
