"""Normalized Zhihu payloads and extracted body content."""

from dataclasses import dataclass
from typing import Any, Literal

from curl_cffi.requests import BrowserTypeLiteral

from .common import safe_int


@dataclass(frozen=True, slots=True)
class Page:
    data: dict[str, Any]
    headers: dict[str, str]
    browser: BrowserTypeLiteral

    def entity(self, kind: str, item_id: str) -> dict[str, Any] | None:
        state = self.data.get("initialState")
        entities = state.get("entities") if isinstance(state, dict) else None
        items = entities.get(kind) if isinstance(entities, dict) else None
        item = items.get(item_id) if isinstance(items, dict) else None
        return item if isinstance(item, dict) else None

    def first_answer_id(self, question_id: str) -> str | None:
        state = self.data.get("initialState")
        question = state.get("question") if isinstance(state, dict) else None
        answers = question.get("answers") if isinstance(question, dict) else None
        listing = answers.get(question_id) if isinstance(answers, dict) else None
        ids = listing.get("ids") if isinstance(listing, dict) else None
        if (
            isinstance(ids, list)
            and ids
            and isinstance(ids[0], dict)
            and (target := ids[0].get("target"))
        ):
            return str(target)
        return None


@dataclass(frozen=True, slots=True)
class AuthorData:
    name: str
    avatar_url: str | None
    headline: str


@dataclass(frozen=True, slots=True)
class Post:
    title: str
    html: str
    excerpt: str
    timestamp: int | None
    author: AuthorData | None
    column: str
    voteups: int | None
    comments: int | None
    favorites: int | None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "Post":
        """Read the fields shared by articles, answers, and pins.

        Args:
            payload: A Zhihu entity or API response.

        Returns:
            The normalized post.
        """
        author = None
        raw_author = payload.get("author")
        if isinstance(raw_author, dict) and (
            name := str(raw_author.get("name") or "").strip()
        ):
            author = AuthorData(
                name,
                str(
                    raw_author.get("avatarUrl") or raw_author.get("avatar_url") or ""
                ).strip()
                or None,
                str(raw_author.get("headline") or raw_author.get("description") or ""),
            )
        column = payload.get("column")
        html = (
            payload.get("content_html")
            or payload.get("contentHtml")
            or payload.get("content")
        )
        return cls(
            title=str(payload.get("title") or ""),
            html=html if isinstance(html, str) else "",
            excerpt=str(payload.get("excerpt") or ""),
            timestamp=safe_int(
                payload.get("createdTime")
                or payload.get("created")
                or payload.get("created_time")
                or payload.get("updated_time")
            ),
            author=author,
            column=str(column.get("title") or "").strip()
            if isinstance(column, dict)
            else "",
            voteups=safe_int(payload.get("voteupCount", payload.get("voteup_count"))),
            comments=safe_int(
                payload.get("commentCount", payload.get("comment_count"))
            ),
            favorites=safe_int(
                payload.get("favlistsCount")
                or payload.get("favoriteCount")
                or payload.get("favlists_count")
                or payload.get("favorite_count")
            ),
        )


@dataclass(frozen=True, slots=True)
class Question:
    title: str
    detail: str
    answer_count: int | None
    follower_count: int | None
    visit_count: int | None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "Question":
        """Convert the question entity used by the question and answer routes.

        Args:
            payload: Raw question entity.

        Returns:
            The normalized question.
        """
        return cls(
            str(payload.get("title") or ""),
            str(payload.get("detail") or "").strip(),
            safe_int(payload.get("answerCount", payload.get("answer_count"))),
            safe_int(payload.get("followerCount", payload.get("follower_count"))),
            safe_int(payload.get("visitCount", payload.get("visit_count"))),
        )


@dataclass(frozen=True, slots=True)
class BodyBlock:
    kind: Literal["text", "image", "quote"]
    value: str
    alt: str = ""
    dimensions: tuple[int, int] | None = None


@dataclass(slots=True)
class VideoEntry:
    url: str
    cover_url: str | None = None


type BodyItem = BodyBlock | VideoEntry


@dataclass(frozen=True, slots=True)
class Body:
    text: str
    blocks: list[BodyItem]
