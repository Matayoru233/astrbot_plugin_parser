"""Preview public Douban movie and book subjects."""

from re import Match
from typing import ClassVar
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError, VerificationRequiredError
from ..models import Author, ImageContent, ParseResult, Platform, SendGroup, TextContent
from ..utils.url import is_trusted_https_url
from ..utils.webpage import MOBILE_PAGE_HEADERS, fetch_public_page
from .base import BaseParser, handle


class DoubanParser(BaseParser):
    """Show a subject's cover, rating, details and public synopsis."""

    platform: ClassVar[Platform] = Platform("douban", "豆瓣")
    DOMAINS = ("movie.douban.com", "book.douban.com", "m.douban.com", "sec.douban.com")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    @handle(
        "douban.com/",
        r"(?<![\w.@/-])https?://(?:(?P<desktop>movie|book)\.douban\.com/|"
        r"m\.douban\.com/(?P<mobile>movie|book)/)subject/([1-9]\d{0,18})/?"
        r"(?=$|[\s?#<>\])，。！？])",
    )
    async def _parse_subject(self, searched: Match[str]) -> ParseResult:
        """Fetch a public movie or book subject and read its visible fields.

        Args:
            searched: The matched desktop or mobile subject URL.

        Returns:
            The public subject overview and available cover.
        """
        desktop, mobile, subject_id = searched.groups()
        kind = desktop or mobile
        host = f"{kind}.douban.com"
        path = f"/subject/{subject_id}"
        url = f"https://{host}{path}/"
        mobile_path = f"/{kind}{path}"
        html, final_url = await fetch_public_page(
            self.session,
            f"https://m.douban.com{mobile_path}/",
            self.DOMAINS,
            headers=MOBILE_PAGE_HEADERS,
        )
        final = urlsplit(final_url)
        if final.hostname == "sec.douban.com":
            raise VerificationRequiredError("豆瓣要求在官方页面完成访问验证")
        if (final.hostname, final.path.rstrip("/")) not in {
            (host, path),
            ("m.douban.com", mobile_path),
        }:
            raise ContentUnavailableError("豆瓣链接未指向同一个条目")
        page = BeautifulSoup(html, "html.parser")
        title = page.select_one("h1, .sub-title")
        info = page.select_one("#info")
        mobile_info = page.select_one(".sub-info")
        if title is None or (info is None and mobile_info is None):
            raise ContentUnavailableError("豆瓣条目信息不可访问")
        synopsis = page.select_one("#link-report .all") or page.select_one(
            '[property="v:summary"], #link-report .intro, #link-report .short, '
            ".subject-intro .bd p, .subject-section_intro .section-intro_desc"
        )
        rating = page.select_one('meta[itemprop="ratingValue"]') or page.select_one(
            ".rating_num"
        )
        author = (
            info.select_one('[rel="v:directedBy"]' if kind == "movie" else "a")
            if info
            else None
        )
        cover = page.select_one('meta[property="og:image"]')
        source = cover.get("content") if cover else None
        if not source and (poster := page.select_one("#mainpic img")):
            source = poster.get("src")
        image = urljoin(final_url, source) if isinstance(source, str) else ""
        details: list[str] = []
        if info:
            for line_break in info.find_all("br"):
                line_break.replace_with("\n")
            details.extend(
                " ".join(line.split())
                for line in info.get_text().splitlines()
                if line.strip()
            )
        elif mobile_info:
            details.extend(
                " ".join(node.get_text(" ", strip=True).split())
                for node in mobile_info.select(".sub-original-title, .sub-meta")
            )
        if rating:
            score = rating.get("content") or rating.get_text(strip=True)
            if isinstance(score, str) and score not in {"", "0", "0.0"}:
                details.append(f"豆瓣评分 {score}")
        if synopsis:
            details.extend(("", synopsis.get_text("\n", strip=True)))
        elif (
            meta := page.select_one('meta[property="og:description"]')
        ) and isinstance(value := meta.get("content"), str):
            details.append(value)
        result = self.result(
            url=url,
            title=title.get_text(" ", strip=True),
            author=Author(author.get_text(strip=True)) if author else None,
            text="\n".join(details),
            contents=[
                ImageContent(
                    self.downloader.download(
                        image, default_suffix=".jpg", headers={"Referer": url}
                    )
                )
            ]
            if is_trusted_https_url(image, ("doubanio.com", "douban.com"))
            else [],
        )
        if result.contents and not self.cfg.send.render_card:
            summary = "\n".join(part for part in (result.header, result.text) if part)
            result.send_groups = [
                SendGroup(contents=[TextContent(summary), *result.contents])
            ]
        return result
