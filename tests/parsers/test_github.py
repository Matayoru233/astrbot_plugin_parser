"""Exercise GitHub repository parsing and search."""

from unittest.mock import AsyncMock

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import MediaSource, Post
from data.plugins.astrbot_plugin_parser.core.parsers import GitHubParser
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import body_text


@pytest.mark.asyncio
async def test_github_search_returns_parseable_repositories(
    make_parser, http, response, downloader
):
    parser = make_parser(GitHubParser)
    url = "https://github.com/example/project"
    avatar = "https://avatars.githubusercontent.com/u/42?v=4"
    http.get.side_effect = None
    http.get.return_value = response(
        {
            "items": [
                {
                    "id": 42,
                    "html_url": url,
                    "description": "Example repository",
                    "stargazers_count": 12,
                    "owner": {"avatar_url": avatar},
                },
                {
                    "id": 43,
                    "html_url": f"{url}.wiki",
                    "description": None,
                    "owner": {"avatar_url": "https://example.invalid/avatar.jpg"},
                },
                {"id": 44, "html_url": f"{url}/issues/1"},
            ]
        }
    )

    assert parser.supports_search
    assert await parser.search("  example language:python  ", page=2, count=3) == [
        Post(
            parser.platform,
            contents=None,
            source_id="42",
            title="example/project",
            url=url,
        ),
        Post(
            parser.platform,
            contents=None,
            source_id="43",
            title="example/project.wiki",
            url=f"{url}.wiki",
        ),
    ]
    downloader.download.assert_not_called()
    args, kwargs = http.get.call_args
    assert args == ("https://api.github.com/search/repositories",)
    assert kwargs["params"] == {
        "q": "example language:python",
        "page": 2,
        "per_page": 3,
    }
    assert {"authorization", "cookie"}.isdisjoint(
        header.lower() for header in kwargs["headers"]
    )


@pytest.mark.asyncio
async def test_selected_repository_parses_repo_card(
    make_parser, http, response, downloader, monkeypatch, tmp_path
):
    parser = make_parser(GitHubParser)
    url = "https://github.com/example/project"
    avatar_url = "https://avatars.githubusercontent.com/u/42?v=4"
    avatar_path = tmp_path / "avatar.jpg"
    avatar_path.write_bytes(b"avatar")
    downloader.download.return_value = MediaSource.from_url(
        avatar_url, AsyncMock(return_value=avatar_path)
    )
    http.get.side_effect = [
        response(
            {
                "items": [
                    {
                        "id": 42,
                        "html_url": url,
                        "description": "Repository",
                        "stargazers_count": 12,
                    }
                ]
            }
        ),
        response(
            {
                "full_name": "example/project",
                "html_url": url,
                "description": "Repository description",
                "stargazers_count": 29,
                "forks_count": 14,
                "owner": {"login": "example", "avatar_url": avatar_url},
            }
        ),
    ]
    service = ParserService(parser.cfg)
    monkeypatch.setattr(
        service, "get_parser", lambda name: parser if name == "github" else None
    )

    [candidate] = await parser.search("project")
    result = await service.parse_search_result(candidate)

    assert result.title == "example/project"
    assert result.url == url
    assert result.author is not None and result.author.name == "example"
    assert result.author.avatar is not None
    assert result.author.avatar.url == avatar_url
    assert body_text(result) == "Repository description"
    assert result.favorite_count == 29
    assert result.share_count == 14
    downloader.download.assert_called_once_with(avatar_url, default_suffix=".jpg")
    args, _kwargs = http.get.call_args
    assert args == ("https://api.github.com/repos/example/project",)


@pytest.mark.asyncio
async def test_github_search_rejects_missing_items(make_parser, http, response):
    parser = make_parser(GitHubParser)
    http.get.side_effect = None
    http.get.return_value = response({"total_count": 0})

    with pytest.raises(ParseException, match="无效结果"):
        await parser.search("example")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers"), [(403, {"X-RateLimit-Remaining": "0"}), (429, {})]
)
async def test_github_search_reports_rate_limit(
    make_parser, http, response, status, headers
):
    parser = make_parser(GitHubParser)
    http.get.side_effect = None
    http.get.return_value = response(status=status, headers=headers)

    with pytest.raises(ParseException, match="请求过于频繁"):
        await parser.search("example")


@pytest.mark.asyncio
async def test_github_only_accepts_repository_homepage(
    make_parser, http, response, downloader
):
    parser = make_parser(GitHubParser)
    url = "https://github.com/example/project"
    with pytest.raises(ParseException):
        parser.search_url(f"{url}/issues/1")
    http.get.side_effect = [
        response(
            {
                "full_name": "example/project",
                "description": None,
                "owner": {"login": "example"},
            }
        )
    ]
    result = await parser.parse(*parser.search_url(url))
    assert result.title == "example/project"
    assert result.author is not None and result.author.name == "example"
    assert result.author.avatar is None
    assert result.contents == []
    downloader.download.assert_not_called()
