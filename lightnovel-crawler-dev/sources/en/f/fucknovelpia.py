# -*- coding: utf-8 -*-
"""Crawler for FUCKNOVELPIA (https://fucknovelpia.com).

Site shape (from captured pages):
* Novel page ``/novel/<slug>`` is server-rendered, oldest chapter first, in
  ``ol#chapter-list``. Short novels list every chapter there. Long novels are rendered
  PARTIALLY (``data-ssr-partial="1"``, only about 100 rows, ``data-ssr-total`` holds the real
  count) and the site's own script loads the rest from
  ``/v2/api_chapter_list.php?hash=<hash>[&v=<version>]`` -> ``{"chapters": [{n, key, label}]}``.
  ``parse_chapter_list`` does the same request, so every chapter is found.
* Chapter page ``/chapter.php?hash=<40-hex>&ch=<4-digit>`` sits behind a
  Cloudflare Turnstile challenge. The scraper escalates to its solver on its own;
  this source only has to notice a challenge page that slipped through.
* Chapter text lives in ``div#reader``: a leading ``<h2>CH n</h2>`` followed by ``<p>``s.
  The site gives chapters no real titles, only numbers.
* The ``nts``/``nt`` query tokens on the "next chapter" links are not needed; the
  canonical chapter URL has only ``hash`` and ``ch``.
* Covers live on a separate CDN host (``img.kfcok.net/covers/<hash>/``) as
  ``cover.webp`` (full size, ``data-full-cover`` / ``og:image``) and ``cover_thumb.jpg``
  (the ``<img src>``). The CDN needs no cookies, only a normal browser request with the
  site as Referer, so covers are fetched directly first (no Cloudflare solve for an
  image) and through the scraper session only as a fallback.
"""

from __future__ import annotations

import io
import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Iterable, List
from urllib.parse import parse_qs, urlencode, urlparse

from scraper import PageSoup

from lncrawl.context import ctx
from lncrawl.core import Chapter, Novel, SearchResult, SoupTemplate
from lncrawl.exceptions import LNException
from lncrawl.utils.file_tools import atomic_write

_COVER_URL_RE = re.compile(r"^(https?://[^/]+/covers/[0-9a-f]+/)cover(?:_thumb)?\.\w+(?:\?.*)?$", re.I)
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)
_MAX_COVER_BYTES = 15 * 1024 * 1024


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
        """Prefer the full-size cover, then the thumbnail, then og:image.

        Placeholder images (``fnp-fallback-cover``) are never used as a cover.
        """
        urls: List[str] = []
        tag = soup.select_one(self.novel_cover_selector)
        if tag is not None:
            urls += [tag.get("data-full-cover"), tag.get("src")]
        meta = soup.select_one("meta[property='og:image']")
        if meta is not None:
            urls.append(meta.get("content"))
        for src in urls:
            src = str(src or "").strip()
            if src and "fnp-fallback-cover" not in src and not src.startswith("data:"):
                novel.cover_url = self.absolute_url(src)
                return
        super().parse_cover(soup, novel)

    @staticmethod
    def _cover_candidates(cover_url: str) -> List[str]:
        """The given URL first, then the other known size of the same cover."""
        match = _COVER_URL_RE.match(cover_url or "")
        if not match:
            return [cover_url] if cover_url else []
        base = match.group(1)
        others = [base + "cover.webp", base + "cover_thumb.jpg"]
        return [cover_url] + [u for u in others if u != cover_url]

    def _download_image_direct(self, url: str, output_file: Path) -> None:
        """Plain HTTP fetch with the site as Referer. Saved as JPEG like every other cover."""
        from PIL import Image

        if output_file.is_file():
            os.utime(output_file)
            return
        referer = str(getattr(self.scraper, "origin", None) or self.base_url[0])
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": _BROWSER_UA,
                "Referer": referer,
                "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(request, timeout=25) as resp:
            data = resp.read(_MAX_COVER_BYTES + 1)
        if not data or len(data) > _MAX_COVER_BYTES:
            raise LNException(f"Cover has an unusable size ({len(data)} bytes)")
        img = Image.open(io.BytesIO(data))
        img.load()
        if img.mode not in ("L", "RGB", "YCbCr", "RGBX"):
            img = img.convert("RGBA").convert("RGB") if img.mode == "RGBa" else img.convert("RGB")
        with atomic_write(output_file) as tmp:
            img.save(tmp, "JPEG", optimized=True)

    def download_cover(self, cover_url: str, cover_file: Path) -> None:
        for url in self._cover_candidates(cover_url):
            # Direct first: it needs no Cloudflare clearance and never opens a solve window.
            for fetch in (self._download_image_direct, self.download_image):
                try:
                    fetch(url, cover_file)
                    ctx.logger.debug(f"Cover saved: {url} -> {cover_file}")
                    return
                except Exception as exc:
                    ctx.logger.debug(f"Cover attempt failed ({fetch.__name__}): {url}: {exc}")
        ctx.logger.warn(f"Cover download failed for every size: {cover_url}")
        # Same end state as before: a generated cover (or an error if that is disabled).
        super().download_cover("", cover_file)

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

    @staticmethod
    def _to_int(value) -> int:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return 0

    def parse_chapter_list(self, tag: PageSoup, novel: Novel, volume=None) -> None:
        super().parse_chapter_list(tag, novel, volume)
        try:
            self._complete_chapter_list(tag, novel)
        except Exception:
            ctx.logger.warn("Could not complete the chapter list", exc_info=True)

    def _complete_chapter_list(self, soup: PageSoup, novel: Novel) -> None:
        main = soup.select_one("main[data-novel-hash]")
        chapter_list = soup.select_one("ol#chapter-list")
        book_hash = str(main.get("data-novel-hash") or "") if main else ""
        if not book_hash and novel.chapters:
            book_hash = (parse_qs(urlparse(novel.chapters[0].url).query).get("hash") or [""])[0]
        if not book_hash:
            return
        version = (str(main.get("data-novel-version") or "main") if main else "main") or "main"
        partial = bool(chapter_list) and str(chapter_list.get("data-ssr-partial") or "") == "1"
        total = max(
            self._to_int(chapter_list.get("data-ssr-total")) if chapter_list else 0,
            self._to_int(main.get("data-novel-total")) if main else 0,
        )
        have = len(novel.chapters)
        if not partial and total <= have:
            return  # the page already listed everything

        full = self._fetch_full_chapter_list(book_hash, version)
        if full and len(full) > have:
            novel.chapters = []
            for item in full:
                key = str(item.get("key") or "").strip()
                if not key:
                    continue
                number = self._to_int(item.get("n")) if item.get("n") is not None else self._to_int(key)
                label = str(item.get("label") or "").strip()
                novel.add_chapter(
                    url=self._chapter_url(book_hash, key, version),
                    title=label or f"Chapter {number or len(novel.chapters) + 1}",
                )
            ctx.logger.info(f"Chapter list: {have} on the page, {len(novel.chapters)} from the site's list API")
            return

        # The API did not answer. Chapter URLs are numbered, so continue the numbering up to
        # the total the page states (only when the rows we have run 1, 2, 3 ... without gaps).
        keys = [self._to_int((parse_qs(urlparse(c.url).query).get("ch") or [""])[0]) for c in novel.chapters]
        width = max((len((parse_qs(urlparse(c.url).query).get("ch") or [""])[0]) for c in novel.chapters), default=4)
        if keys and total > have and keys == list(range(keys[0], keys[0] + len(keys))):
            for number in range(keys[-1] + 1, keys[0] + total):
                novel.add_chapter(
                    url=self._chapter_url(book_hash, str(number).zfill(width), version),
                    title=f"Chapter {number}",
                )
            ctx.logger.warn(
                f"Chapter list API unavailable: continued the numbering from {have} to {len(novel.chapters)} chapters"
            )

    def _fetch_full_chapter_list(self, book_hash: str, version: str) -> List[dict]:
        params = {"hash": book_hash}
        if version != "main":
            params["v"] = version
        url = f"{self.scraper.origin}v2/api_chapter_list.php?{urlencode(params)}"
        try:
            data = self.scraper.get_json(url)
            if isinstance(data, (str, bytes)):
                data = json.loads(data)
        except Exception as exc:
            ctx.logger.warn(f"Chapter list API failed: {exc}")
            return []
        items = data.get("chapters") if isinstance(data, dict) else None
        items = [i for i in (items or []) if isinstance(i, dict) and i.get("key")]
        # oldest first, as on the page
        if items and all(str(i.get("key")).strip().isdigit() for i in items):
            items.sort(key=lambda i: self._to_int(i.get("key")))
        return items

    def _chapter_url(self, book_hash: str, key: str, version: str = "main") -> str:
        params = {"hash": book_hash, "ch": key}
        if version and version != "main":
            params["v"] = version
        return f"{self.scraper.origin}chapter.php?{urlencode(params)}"

    def parse_chapter_title(self, soup: PageSoup, chapter: Chapter) -> None:
        tag = soup.select_one(self.chapter_title_selector)
        title = (tag.text if tag else soup.text).strip()
        chapter.title = title or f"Chapter {chapter.id}"

    def parse_chapter_url(self, soup: PageSoup, chapter: Chapter) -> None:
        chapter.url = self._clean_chapter_url(soup.get("href"))

    def build_chapter_url(self, chapter: Chapter) -> str:
        return self._clean_chapter_url(chapter.url)

    def _clean_chapter_url(self, href: str) -> str:
        """Keep only ``hash``, ``ch`` and ``v`` (drops the one-shot ``nts``/``nt`` tokens)."""
        url = self.absolute_url(href)
        query = parse_qs(urlparse(url).query)
        try:
            params = {"hash": query["hash"][0], "ch": query["ch"][0]}
            if query.get("v") and query["v"][0] != "main":
                params["v"] = query["v"][0]
            return f"{self.scraper.origin}chapter.php?{urlencode(params)}"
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
