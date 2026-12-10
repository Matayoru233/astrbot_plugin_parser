"""Request Zhihu pages and JSON endpoints."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession, BrowserTypeLiteral, RequestsError

from astrbot.api import logger

from ...exception import LoginRequiredError, ParseException
from ...utils.cookie import CookieJar
from .common import ARTICLE_BASE_URL, BASE_URL
from .models import Page


@dataclass(frozen=True, slots=True)
class Response:
    status: int
    url: str
    text: str


class ZhihuClient:
    """Fetch Zhihu HTML or API data using the parser's network settings."""

    def __init__(
        self,
        *,
        headers: dict[str, str],
        ios_headers: dict[str, str],
        android_headers: dict[str, str],
        cookie_jar: CookieJar,
        proxy: str | None,
        timeout: int,
    ):
        self._headers = headers
        self._profiles: tuple[tuple[BrowserTypeLiteral, dict[str, str]], ...] = (
            ("chrome", headers),
            ("safari_ios", ios_headers),
            ("chrome_android", android_headers),
        )
        self._cookies = cookie_jar
        self._proxy = proxy
        self._timeout = timeout

    async def fetch(
        self,
        url: str,
        validate: Callable[[Page], bool],
        *,
        json_endpoint: bool = False,
    ) -> Page:
        """Read and validate a Zhihu response.

        Args:
            url: Canonical page or JSON endpoint URL.
            validate: Test whether the response contains the requested content.
            json_endpoint: Whether to expect JSON instead of HTML with page state.

        Returns:
            The payload and the request headers and browser profile used to fetch it.

        Raises:
            ParseException: No response contained the requested content.
        """
        last_error: Exception | None = None
        denied = False
        login_required = False
        received_payload = False
        for browser, base_headers in self._profiles:
            headers = self._request_headers(url, base_headers, json_endpoint)
            try:
                response = await self._get(url, headers, browser)
                body = response.text.lower()
                if (
                    'id="zh-zse-ck"' in body
                    or "static.zhihu.com/zse-ck/" in body
                    or 'appname":"zse_ck"' in body
                    or (response.status == 403 and "zse-ck" in body)
                ):
                    denied = True
                    continue
                if (
                    response.status == 401
                    or "/signin" in response.url
                    or "/signup" in response.url
                    or "<title>知乎 - 有问题，就会有答案</title>" in body
                ):
                    login_required = True
                    continue
                if response.status == 403:
                    denied = True
                    continue
                if response.status >= 400:
                    continue

                if json_endpoint:
                    raw = response.text
                else:
                    script = BeautifulSoup(response.text, "html.parser").select_one(
                        'script#js-initialData[type="text/json"]'
                    )
                    if script is None:
                        continue
                    raw = script.get_text(strip=True)
                data = json.loads(raw)
            except (RequestsError, ValueError) as exc:
                last_error = exc
                logger.debug(f"Zhihu {browser} request failed for {url}: {exc!r}")
                continue

            if not isinstance(data, dict):
                continue
            received_payload = True
            page = Page(data, headers, browser)
            if validate(page):
                return page

        if not json_endpoint:
            fallback = await self._fetch_api_page(url, validate)
            if fallback is not None:
                return fallback

        if login_required:
            raise LoginRequiredError("知乎抓取失败：内容需要登录，请配置有效 Cookies")
        if denied:
            raise ParseException("知乎抓取失败：请求受限，请检查 Cookies 或稍后再试")
        if received_payload:
            raise ParseException("知乎抓取失败：未拿到目标知乎数据")
        raise ParseException("知乎请求失败") from last_error

    async def _fetch_api_page(
        self, url: str, validate: Callable[[Page], bool]
    ) -> Page | None:
        """Read the API equivalent of an article or answer page.

        Args:
            url: Canonical Zhihu page URL.
            validate: Test whether the normalized payload matches the target.

        Returns:
            API data in page-state form, or None if it is unavailable.
        """
        path = urlsplit(url).path
        question_id = None
        if match := re.fullmatch(r"/question/(\d+)/answer/(\d+)/?", path):
            question_id, entity_id = match.groups()
            kind = "answers"
            api_url = (
                f"{BASE_URL}/api/v4/answers/{entity_id}?include="
                "content,excerpt,author,question,voteup_count,comment_count,"
                "thanks_count,liked_count,favlists_count,favorite_count,created,created_time"
            )
        elif match := re.fullmatch(r"/p/(\d+)/?", path):
            entity_id = match[1]
            kind = "articles"
            api_url = f"{ARTICLE_BASE_URL}/api/articles/{entity_id}"
        else:
            return None

        headers = self._request_headers(api_url, self._headers, json_endpoint=True)
        browser: BrowserTypeLiteral = "chrome"
        try:
            response = await self._get(api_url, headers, browser)
            if response.status >= 400:
                return None
            data = json.loads(response.text)
        except (RequestsError, ValueError) as exc:
            logger.debug(f"Zhihu API request failed for {url}: {exc!r}")
            return None

        if not isinstance(data, dict) or "error" in data:
            return None
        if str(data.get("id", entity_id)) != entity_id or not any(
            data.get(field) for field in ("content", "excerpt", "title")
        ):
            return None

        entities = {kind: {entity_id: data}}
        question = data.get("question")
        if (
            question_id
            and isinstance(question, dict)
            and str(question.get("id", question_id)) == question_id
        ):
            entities["questions"] = {question_id: question}
        page = Page({"initialState": {"entities": entities}}, headers, browser)
        return page if validate(page) else None

    def _request_headers(
        self, url: str, profile: dict[str, str], json_endpoint: bool
    ) -> dict[str, str]:
        headers = profile | {
            name: self._headers[name]
            for name in (
                "accept",
                "accept-language",
                "referer",
                "origin",
                "cache-control",
                "pragma",
            )
        }
        if json_endpoint:
            headers["accept"] = "application/json, text/plain, */*"
        if cookie := self._cookies.get_cookie_header_for_url(url):
            headers["cookie"] = cookie
        return headers

    async def _get(
        self, url: str, headers: dict[str, str], browser: BrowserTypeLiteral
    ) -> Response:
        async with AsyncSession() as session:
            response = await session.get(
                url,
                headers=headers,
                impersonate=browser,
                proxy=self._proxy,
                timeout=self._timeout,
                allow_redirects="cookie" not in headers,
            )
        return Response(response.status_code, str(response.url), response.text)
