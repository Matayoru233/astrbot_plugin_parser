"""Search public GitHub repositories and build their preview cards."""

from re import Match, fullmatch
from typing import ClassVar

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError, ParseException
from ..models import Author, Platform, Post, TextContent
from ..utils.counts import parse_count
from ..utils.url import is_trusted_https_url
from .base import BaseParser, handle


class GitHubParser(BaseParser):
    """Search public repositories and render repository preview cards."""

    platform: ClassVar[Platform] = Platform("github", "GitHub")
    REPOSITORY_PATTERN = (
        r"\A\s*(?<![\w.@/-])https://github\.com/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})/"
        r"(?P<repo>[A-Za-z0-9_.-]{1,100})/?(?:[?#][^\s<>]*)?\s*\Z"
    )

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """Search public repositories using GitHub's anonymous REST API.

        Args:
            keyword: Search terms and optional GitHub repository qualifiers.
            page: One-based result page.
            count: Requested page size, capped at 100.

        Returns:
            Repository results in GitHub's best-match order.

        Raises:
            ParseException: GitHub rate limits the request or returns an invalid payload.
            aiohttp.ClientResponseError: GitHub returns another HTTP error.
        """
        keyword = keyword.strip()
        page = max(1, page)
        count = min(count, 100)
        if not keyword or count < 1 or (page - 1) * count >= 1000:
            return []

        async with self.session.get(
            "https://api.github.com/search/repositories",
            params={"q": keyword, "page": page, "per_page": count},
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "astrbot-plugin-parser",
            },
        ) as response:
            if response.status == 429 or (
                response.status == 403
                and (
                    response.headers.get("X-RateLimit-Remaining") == "0"
                    or "Retry-After" in response.headers
                )
            ):
                raise ParseException("GitHub 仓库搜索请求过于频繁，请稍后再试")
            response.raise_for_status()
            payload = await response.json()

        rows = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise ParseException("GitHub 仓库搜索返回了无效结果")

        results = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            repo_id, url = row.get("id"), row.get("html_url")
            if not isinstance(repo_id, int) or not isinstance(url, str):
                continue
            if (repo_match := fullmatch(self.REPOSITORY_PATTERN, url)) is None:
                continue
            results.append(
                Post(
                    platform=self.platform,
                    contents=None,
                    source_id=str(repo_id),
                    title=f"{repo_match['owner']}/{repo_match['repo']}",
                    url=url,
                )
            )
        return results

    @handle("github.com/", REPOSITORY_PATTERN)
    async def _parse_repository(self, searched: Match[str]) -> Post:
        owner, repo = searched.group("owner", "repo")
        if owner.casefold() in {
            "orgs",
            "users",
            "settings",
            "topics",
            "collections",
            "features",
            "marketplace",
            "sponsors",
            "apps",
        } or repo in {".", ".."}:
            raise ContentUnavailableError("链接不是 GitHub 仓库主页")
        url = f"https://github.com/{owner}/{repo}"
        async with self.session.get(
            f"https://api.github.com/repos/{owner}/{repo}",
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "astrbot-plugin-parser",
            },
        ) as response:
            if response.status == 404:
                raise ContentUnavailableError("GitHub 仓库不存在或已删除")
            if response.status == 429 or (
                response.status == 403
                and (
                    response.headers.get("X-RateLimit-Remaining") == "0"
                    or "Retry-After" in response.headers
                )
            ):
                raise ParseException("GitHub 仓库请求过于频繁，请稍后再试")
            response.raise_for_status()
            payload = await response.json()
        if not isinstance(payload, dict):
            raise ParseException("GitHub 仓库返回了无效结果")

        full_name = payload.get("full_name")
        if not isinstance(full_name, str) or not full_name.strip():
            full_name = f"{owner}/{repo}"
        page_url = payload.get("html_url")
        if not isinstance(page_url, str) or not page_url.startswith(
            "https://github.com/"
        ):
            page_url = url
        description = payload.get("description")
        text = description.strip() if isinstance(description, str) else ""

        owner_payload = payload.get("owner")
        owner_payload = owner_payload if isinstance(owner_payload, dict) else {}
        author_name = owner_payload.get("login")
        author_name = (
            author_name.strip()
            if isinstance(author_name, str) and author_name.strip()
            else owner
        )
        avatar = None
        avatar_url = owner_payload.get("avatar_url")
        if isinstance(avatar_url, str) and is_trusted_https_url(
            avatar_url, ("githubusercontent.com",)
        ):
            avatar = self.downloader.download(avatar_url, default_suffix=".jpg")

        return Post(
            platform=self.platform,
            url=page_url,
            title=full_name.strip(),
            author=Author(author_name, avatar=avatar),
            contents=[TextContent(text)] if text else [],
            favorite_count=parse_count(payload.get("stargazers_count")),
            share_count=parse_count(payload.get("forks_count")),
        )
