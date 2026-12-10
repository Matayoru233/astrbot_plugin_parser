"""Public contract for the media-parser service."""

from typing import Literal, NotRequired, Protocol, TypedDict

from astrbot.api.star import service_contract


class PlatformInfo(TypedDict):
    """Identify a parser platform by its stable name and display label."""

    name: str
    display_name: str


class PlatformCapability(PlatformInfo):
    """Describe an enabled platform and whether it supports search."""

    supports_search: bool


class SearchResponse(TypedDict):
    """Return the first matching batch and the platforms tried in order."""

    platform: str | None
    attempted_platforms: list[str]
    results: list[dict[str, str | int]]


class MediaAsset(TypedDict):
    """Describe a media URL and the outcome of any requested download."""

    url: str | None
    path: str | None
    size_bytes: int | None
    error: Literal["limit", "unavailable"] | None


type MediaKind = Literal["audio", "dynamic", "file", "graphics", "image", "video"]


class ContentItem(TypedDict):
    """Describe an ordered text block or media item."""

    kind: Literal["text"] | MediaKind
    text: NotRequired[str]
    media: NotRequired[MediaAsset]
    cover: NotRequired[MediaAsset]
    name: NotRequired[str]


class AuthorInfo(TypedDict):
    """Describe an author and their optional avatar."""

    name: str
    description: str
    avatar: MediaAsset | None


class ParseResponse(TypedDict):
    """Describe a parsed post, its ordered contents, and any repost."""

    platform: PlatformInfo
    url: str | None
    title: str
    text: str
    timestamp: int | None
    author: AuthorInfo | None
    contents: list[ContentItem]
    repost: "ParseResponse | None"


@service_contract("media-parser")
class MediaParser(Protocol):
    """Discover platforms, search for media, and parse supported links."""

    async def list_platforms(self) -> list[PlatformCapability]:
        """List enabled platforms in configuration order.

        Returns:
            Platform identifiers, display names, and search capabilities.
        """
        ...

    async def search(
        self,
        query: str,
        *,
        platform: str | None = None,
        page: int = 1,
        limit: int = 10,
    ) -> SearchResponse:
        """Search the specified platform or return the first non-empty batch.

        Args:
            query: Search phrase.
            platform: Platform name, or None to try platforms in configured order.
            page: One-based result page.
            limit: Maximum number of results to return.

        Returns:
            Candidates with parseable URLs, the matching platform, and the
            platforms tried. The matching platform is None when there are no results.

        Raises:
            ValueError: The query is empty, page or limit is below one, or the
                requested platform is unavailable for search.
        """
        ...

    async def parse(
        self,
        url: str,
        *,
        platform: str | None = None,
        download_media: bool = False,
    ) -> ParseResponse:
        """Parse a link and optionally download the returned media.

        Args:
            url: Media URL or a parser-supported identifier.
            platform: Platform name to restrict matching, or None for auto-detection.
            download_media: Load media, covers, and avatars into temporary files.

        Returns:
            Metadata and ordered content. Media URLs may be absent. Downloaded
            files are temporary and individual download errors are reported on
            the affected assets.

        Raises:
            ValueError: The input is empty or no enabled parser supports it.
            RuntimeError: The platform reports a parsing error.
        """
        ...
