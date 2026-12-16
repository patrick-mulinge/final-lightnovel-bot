# -*- coding: utf-8 -*-
"""Crawler for FUCKNOVELPIA (https://fucknovelpia.com).

Site shape (from captured pages):
* Novel page ``/novel/<slug>`` is server-rendered and lists EVERY chapter in
  ``ol#chapter-list`` (the UI only hides rows past 50), oldest first.
* Chapter page ``/chapter.php?hash=<40-hex>&ch=<4-digit>`` sits behind a
  Cloudflare Turnstile challenge. The scraper escalates to its solver on its own;
  this source only has to notice a challenge page that slipped through.
* Chapter text lives in ``div#reader``: a leading ``<h2>CH n</h2>`` followed by ``<p>``s.
  The site gives chapters no real titles, only numbers.
* The ``nts``/``nt`` query tokens on the "next chapter" links are not needed; the
  canonical chapter URL has only ``hash`` and ``ch``.
"""

from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import parse_qs, urlencode, urlparse

from scraper import PageSoup

from lncrawl.core import Chapter, Novel, SearchResult, SoupTemplate
from lncrawl.exceptions import LNException


class FucknovelpiaCrawler(SoupTemplate):
    base_url = ["https://fucknovelpia.com/"]
    can_search = True
    # Chapters are gated by a challenge and the reader has a "reading too fast"
    # throttle, so stay well below the default rate.
    request_rate_limit = 0.5

    novel_title_selector = "h1.novel-title"
    novel_cover_selector = ".novel-hero__cover img"
    novel_author_selector = "p.novel-by a"
    novel_tags_selector = ".novel-tags a"
    novel_synopsis_selector = ".novel-hero__desc .novel-desc-clamp"

    chapter_list_selector = "ol#chapter-list li a[href*='chapter.php']"
    chapter_title_selector = ".chapter-item-main"
    chapter_url_selector = ""  # the <a> itself
    chapter_body_selector = "div#reader"

    search_item_list_selector = "li.book.card-book a[href*='/novel/']"
    search_item_title_selector = ".book__title"
    search_item_info_selector = ".book__sub"

    def initialize(self) -> None:
        self.cleaner.bad_css.update(
            {
                "h2",  # the "CH n" banner at the top of every body
                ".r-quality",
                ".translation-quality-warning",
                "script",
                "style",
            }
        )

    # ------------------------------------------------------------------ search

    def build_search_url(self, query: str) -> str:
        return f"{self.scraper.origin}search.php?{urlencode({'q': query})}"

    def select_search_item_list(self, query: str) -> Iterable[PageSoup]:
        soup = self.scraper.get_soup(self.build_search_url(query))
        seen: set = set()
        for tag in soup.select(self.search_item_list_selector):
            href = str(tag.get("href") or "")
            if href and href not in seen:
                seen.add(href)
                yield tag

    def parse_search_item_url(self, soup: PageSoup) -> str:
        return self.absolute_url(soup.get("href"))

    def parse_search_item_title(self, soup: PageSoup) -> str:
        tag = soup.select_one(self.search_item_title_selector)
        return (tag.text or soup.text).strip()

    def parse_search_item_info(self, soup: PageSoup) -> str:
        tag = soup.select_one(self.search_item_info_selector)
        return tag.text.strip() if tag else ""

    # ------------------------------------------------------------------- novel

    def parse_cover(self, soup: PageSoup, novel: Novel) -> None:
        tag = soup.select_one(self.novel_cover_selector)
        src = tag.get("data-full-cover") or tag.get("src")
        if src:
            novel.cover_url = self.absolute_url(src)
            return
        super().parse_cover(soup, novel)

    def parse_authors(self, soup: PageSoup, novel: Novel) -> None:
        super().parse_authors(soup, novel)
        if (novel.author or "").strip().lower() == "unknown author":
            novel.author = ""

    def parse_tags(self, soup: PageSoup, novel: Novel) -> None:
        tags = []
        for tag in soup.select(self.novel_tags_selector):
            text = tag.text.strip().lstrip("#").strip()
            if text and text not in tags:
                tags.append(text)
        novel.tags = tags

    # ---------------------------------------------------------------- chapters

    def parse_chapter_title(self, soup: PageSoup, chapter: Chapter) -> None:
        tag = soup.select_one(self.chapter_title_selector)
        title = (tag.text if tag else soup.text).strip()
        chapter.title = title or f"Chapter {chapter.id}"

    def parse_chapter_url(self, soup: PageSoup, chapter: Chapter) -> None:
        chapter.url = self._clean_chapter_url(soup.get("href"))

    def build_chapter_url(self, chapter: Chapter) -> str:
        return self._clean_chapter_url(chapter.url)

    def _clean_chapter_url(self, href: str) -> str:
        """Keep only ``hash`` and ``ch`` (drops the one-shot ``nts``/``nt`` tokens)."""
        url = self.absolute_url(href)
        query = parse_qs(urlparse(url).query)
        try:
            return (
                f"{self.scraper.origin}chapter.php?"
                f"{urlencode({'hash': query['hash'][0], 'ch': query['ch'][0]})}"
            )
        except (KeyError, IndexError):
            return url

    def download_chapter(self, chapter: Chapter) -> None:
        url = self.build_chapter_url(chapter)
        soup = self.scraper.get_soup(url)
        body = soup.select_one(self.chapter_body_selector)
        if not body:
            title = soup.select_one("title").text.strip() if soup.select_one("title") else ""
            raise LNException(
                f"Chapter text not found (got page: {title or 'untitled'}); "
                "a Cloudflare check may still be blocking it"
            )
        self.parse_chapter_body(body, chapter)
        if not chapter.body or not re.search(r"<p\b", chapter.body):
            raise LNException("Chapter body was empty after cleaning")
