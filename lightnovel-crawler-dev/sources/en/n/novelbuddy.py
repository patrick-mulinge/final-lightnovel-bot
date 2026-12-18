# -*- coding: utf-8 -*-
import json
import logging
from typing import Any, Dict, Iterable
from urllib.parse import urlparse

from lncrawl.core import Novel, PageSoup, SearchResult, SoupTemplate

logger = logging.getLogger(__name__)

API_URL = "https://api.novelbuddy.me"


class NovelbuddyCrawler(SoupTemplate):
    base_url = [
        "https://novelbuddy.me/",
        "https://novelbuddy.io/",
        "https://novelbuddy.com/",
    ]

    has_mtl = True
    can_search = True

    chapter_body_selector = "article"

    def initialize(self) -> None:
        self.title_data: Dict[str, Any] = {}
        self.api_url = API_URL

    def search(self, query: str) -> Iterable[SearchResult]:
        data = self.scraper.get_json(f"{API_URL}/titles/search", params={"q": query})
        for item in (data.get("data") or {}).get("items") or []:
            yield SearchResult(
                title=item.get("name") or "",
                url=self.absolute_url(item.get("url") or ""),
                info=item.get("status") or "",
            )

    @staticmethod
    def _next_data(soup: PageSoup) -> Dict[str, Any]:
        tag = soup.select_one("script#__NEXT_DATA__")
        if not tag:
            return {}
        raw = tag.string or tag.decode_contents()
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def get_novel_soup(self, novel: Novel) -> PageSoup:
        # Novel pages are /titles/<id>-<slug>. The details are embedded in the page itself
        # (__NEXT_DATA__ -> initialManga), so nothing else has to be asked for. Only the
        # newest fifty chapters are rendered, which is why the full list comes from the API.
        segments = [x for x in urlparse(self.absolute_url(novel.url)).path.split("/") if x]
        soup = self.scraper.get_soup(self.build_novel_url(novel))

        props = (self._next_data(soup).get("props") or {}).get("pageProps") or {}
        manga = props.get("initialManga") or {}
        site_api = ((props.get("siteConfig") or {}).get("apiUrl") or "").rstrip("/")
        if site_api.startswith("http"):
            self.api_url = site_api

        if len(segments) >= 2 and segments[0] == "titles":
            title_id = manga.get("id") or segments[1].split("-", 1)[0]
        elif manga.get("id"):
            title_id = manga["id"]
        else:
            # Old style links (novelbuddy.me/<slug>): ask the API where the novel moved to.
            lookup = self.scraper.get_json(f"{self.api_url}/titles/by-slug/{segments[0]}")
            title_id = lookup["data"]["new_url"].rsplit("/", 1)[-1].split("-", 1)[0]

        if not manga:
            detail = self.scraper.get_json(f"{self.api_url}/titles/{title_id}")
            manga = (detail.get("data") or {}).get("title") or {}

        self.title_data = dict(manga)
        self.title_data["id"] = title_id
        return soup

    def download_chapter(self, chapter: Any) -> None:
        url = self.build_chapter_url(chapter)
        soup = self.scraper.get_soup(url)
        body = soup.select_one(self.chapter_body_selector)
        if body is None or not body.get_text(strip=True):
            # The text is also embedded in the page data (initialChapter.content).
            props = (self._next_data(soup).get("props") or {}).get("pageProps") or {}
            content = (props.get("initialChapter") or {}).get("content")
            if content:
                body = PageSoup.create(content)
        self.parse_chapter_body(body, chapter)

    def parse_chapter_body(self, soup: PageSoup, chapter: Any) -> None:
        for element in soup.select("a, button, nav"):
            label = element.get_text(" ", strip=True).casefold()
            if label in {"previous", "next", "translate to"} or label.startswith("translate to "):
                element.decompose()
        chapter.body = self.cleaner.extract_contents(soup)

    def parse_title(self, soup: PageSoup, novel: Novel) -> None:
        novel.title = self.title_data.get("name") or ""

    def parse_cover(self, soup: PageSoup, novel: Novel) -> None:
        cover = self.title_data.get("cover")
        if cover:
            novel.cover_url = self.absolute_url(cover)

    def parse_authors(self, soup: PageSoup, novel: Novel) -> None:
        names = [a.get("name") for a in self.title_data.get("authors") or []]
        novel.author = ", ".join(name for name in names if name)

    def parse_tags(self, soup: PageSoup, novel: Novel) -> None:
        novel.tags = [
            genre["name"] for genre in self.title_data.get("genres") or [] if genre.get("name")
        ]

    def parse_summary(self, soup: PageSoup, novel: Novel) -> None:
        novel.synopsis = self.cleaner.extract_contents(
            PageSoup.create(self.title_data.get("summary") or "")
        )

    def parse_toc(self, soup: PageSoup, novel: Novel) -> None:
        chapters = self.scraper.get_json(f"{self.api_url}/titles/{self.title_data['id']}/chapters")
        for item in reversed((chapters.get("data") or {}).get("chapters") or []):
            novel.add_chapter(
                title=item.get("name") or "",
                url=self.absolute_url(item.get("url") or ""),
            )
