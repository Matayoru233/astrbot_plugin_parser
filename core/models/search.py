"""Models shared by optional platform search capabilities."""

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class SearchResult:
    """A normalized item returned by a parser's search implementation."""

    platform: str
    item_id: str
    title: str
    url: str
    subtitle: str = ""
    thumbnail: str = ""
    thumbnail_fallbacks: tuple[str, ...] = ()
    """More thumbnail URLs to try, in order, when the first one fails."""
    author: str = ""
    duration: str = ""
    play_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of the search result."""
        data = asdict(self)
        if self.thumbnail_fallbacks:
            data["thumbnail_fallbacks"] = list(self.thumbnail_fallbacks)
        else:
            # Keep the payload of a plain result exactly as before.
            data.pop("thumbnail_fallbacks", None)
        return data


@dataclass(frozen=True, slots=True)
class SearchBatch:
    """Describe the platform batch returned by a fallback search."""

    results: list[SearchResult] = field(default_factory=list)
    platform: str = ""
    attempted_platforms: list[str] = field(default_factory=list)
