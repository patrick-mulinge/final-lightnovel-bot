# -*- coding: utf-8 -*-

import json
import logging
import re
from typing import Any, Dict, Iterable, List, Tuple
from urllib.parse import urlencode, urlparse

from lncrawl.core import Chapter, Crawler, Novel, SearchResult, Volume
from lncrawl.exceptions import LNException

logger = logging.getLogger(__name__)


class WebnovelCrawler(Crawler):
    """Reads the site's own JSON API. Only free chapters are listed."""

    base_url = [
        "https://webnovel.com/",
        "https://www.webnovel.com/",
        "https://m.webnovel.com/",
    ]

    # book id -> [(chapter id, title)] of free chapters already found, so a second
    # visit (preview, then download) only has to look for new ones.
    _known: Dict[str, List[Tuple[str, str]]] = {}

    def initialize(self) -> None:
        self.scraper.origin = "https://webnovel.com/"
        self._token = ""
        self._chapters: Dict[str, dict] = {}  # fetched while listing, reused on download

    def _api(self, path: str, **params: Any) -> dict:
        if not self._token:
            self.scraper.get(f"{self.scraper.origin}stories/novel")
            self._token = self.scraper.cookies.get("_csrfToken") or ""
        query = urlencode({"_csrfToken": self._token, **params})
        reply = self.scraper.get_json(f"{self.scraper.origin}go/pcm/{path}?{query}")
        if not isinstance(reply, dict) or reply.get("code") != 0 or not reply.get("data"):
            message = reply.get("msg") if isinstance(reply, dict) else str(reply)[:100]
            raise LNException(f"Webnovel API error on {path}: {message}")
        return reply["data"]

    def _chapter_info(self, book_id: str, chapter_id: str) -> dict:
        data = self._api(
            "chapter/getContent",
            bookId=book_id,
            chapterId=chapter_id,
            _fsae=0,
            encryptType=3,
        )
        return data.get("chapterInfo") or {}

    @staticmethod
    def _is_locked(info: dict) -> bool:
        # A locked chapter only carries a short preview, never save that.
        return info.get("isAuth") != 1 or bool(info.get("vipStatus") and info.get("price"))

    def search(self, query: str) -> Iterable[SearchResult]:
        try:
            data = self._api(
                "search/result", pageIndex=1, encryptType=3, _fsae=0, keywords=query
            )
            for book in data["bookInfo"]["bookItems"]:
                yield SearchResult(
                    title=book["bookName"],
                    url=f"{self.scraper.origin}book/{book['bookId']}",
                    info="%(categoryName)s | Score: %(totalScore)s" % book,
                )
        except Exception:
            logger.warning("Failed to search Webnovel for %s", query, exc_info=True)

    def _book_id_from_url(self, url: str) -> str:
        for part in urlparse(url).path.split("/"):
            possible_id = part.rsplit("_", 1)[-1]
            if possible_id.isdigit():
                return possible_id
        raise LNException("Webnovel book ID was not found")

    def read_novel(self, novel: Novel) -> None:
        novel.url = re.sub(r"^(https?://)(?:m|www)\.webnovel\.com", r"\1webnovel.com", novel.url, flags=re.I)
        book_id = self._book_id_from_url(novel.url)
        # The novel page already carries the book details. Reading them there avoids the
        # getBookDetail API call, which Cloudflare challenges harder than the page itself.
        book = self._book_from_page(novel.url)
        if not book.get("bookName"):
            book = self._api("book/getBookDetail", bookId=book_id).get("bookInfo") or {}

        novel.title = book.get("bookName") or ""
        if not novel.title:
            raise LNException("Webnovel title was not found")
        novel.author = book.get("authorName") or ""
        novel.synopsis = "".join(
            f"<p>{line.strip()}</p>"
            for line in (book.get("description") or "").splitlines()
            if line.strip()
        )
        tags = [book.get("categoryName") or ""] + [
            (item.get("enTagName") or item.get("tagName") or "") for item in book.get("tagInfos") or []
        ]
        novel.tags = list(dict.fromkeys(t.strip() for t in tags if t and t.strip()))
        novel.cover_url = (
            f"https://book-pic.webnovel.com/bookcover/{book_id}"
            f"?coverUpdateTime={book.get('coverUpdateTime', 0)}&imageMogr2/thumbnail/600x"
        )

        chapters = self._free_chapters(book_id, str(book.get("firstChapterId") or ""))
        total = book.get("chapterNum") or len(chapters)
        if total > len(chapters):
            logger.warning(f"Skipped {total - len(chapters)} paid chapter(s).")

        novel.volumes = [Volume(id=1, title="Volume 1")]
        novel.chapters = [
            Chapter(
                id=number,
                title=title,
                url=f"{self.scraper.origin}book/{book_id}/{chapter_id}",
                volume=1,
                novel_id=book_id,
                chapter_id=chapter_id,
            )
            for number, (chapter_id, title) in enumerate(chapters, 1)
        ]

    @staticmethod
    def _find_book(node: Any, depth: int = 0) -> dict:
        """Find the dict that holds the book details, wherever the page put it."""
        if depth > 8:
            return {}
        if isinstance(node, dict):
            info = node.get("bookInfo")
            if isinstance(info, dict) and info.get("bookName"):
                return info
            if node.get("bookName") and node.get("bookId"):
                return node
            for value in node.values():
                found = WebnovelCrawler._find_book(value, depth + 1)
                if found:
                    return found
        elif isinstance(node, list):
            for value in node[:50]:
                found = WebnovelCrawler._find_book(value, depth + 1)
                if found:
                    return found
        return {}

    def _book_from_page(self, url: str) -> dict:
        # One host only. Cloudflare clearances are kept per site, so trying other hosts
        # (www., m.) here would start a fresh Cloudflare check for each one.
        url = re.sub(r"^(https?://)(?:m|www)\.webnovel\.com", r"\1webnovel.com", url, flags=re.I)
        try:
            soup = self.scraper.get_soup(url)
        except Exception as error:
            print(f"[WEBNOVEL] novel page failed: {type(error).__name__}: {str(error)[:200]}")
            return {}
        tag = soup.select_one("script#__NEXT_DATA__")
        if not tag:
            title = (soup.title.get_text(strip=True) if soup.title else "")[:80]
            print(f"[WEBNOVEL] novel page has no book data (page title: {title!r}, {len(str(soup))} bytes)")
            return {}
        try:
            book = self._find_book(json.loads(tag.string or tag.decode_contents()))
        except Exception as error:
            print(f"[WEBNOVEL] book data unreadable: {error}")
            return {}
        if not book.get("bookName"):
            print("[WEBNOVEL] book data found but has no title")
        return book

    def _free_chapters(self, book_id: str, first_id: str) -> List[Tuple[str, str]]:
        """Follow "next chapter" from the start until the first locked chapter.

        An API failure raises, so a half-read list can never replace a full one.
        """
        known = list(self._known.get(book_id, []))
        print(f"[WEBNOVEL] reading the chapter list (one request per chapter, this can take a while)")
        next_id = first_id
        if known:
            next_id = known.pop()[0]  # ask again: it may have a new "next" by now
        seen = {chapter_id for chapter_id, _ in known}

        while next_id and next_id not in ("-1", "0") and next_id not in seen:
            info = self._chapter_info(book_id, next_id)
            if not info:
                raise LNException(f"Webnovel sent no data for chapter {next_id}")
            if self._is_locked(info):
                break
            seen.add(next_id)
            number = info.get("chapterIndex", len(known) + 1)
            name = info.get("chapterName") or ""
            known.append((next_id, f"Chapter {number}: {name}" if name else f"Chapter {number}"))
            self._chapters[next_id] = info
            next_id = str(info.get("nextChapterId") or "")
            if len(known) % 25 == 0:
                print(f"[WEBNOVEL] reading chapters one by one: {len(known)} so far")

        self._known[book_id] = known
        return known

    def download_chapter(self, chapter: Chapter) -> None:
        book_id = self._book_id_from_url(chapter.url)
        chapter_id = chapter.url.rstrip("/").rsplit("/", 1)[-1]
        info = self._chapters.pop(chapter_id, None) or self._chapter_info(book_id, chapter_id)
        if self._is_locked(info):
            raise LNException(f"Webnovel chapter {chapter_id} is locked")

        parts = [item.get("content", "") for item in info.get("contents") or []]
        if not info.get("isRichFormat"):
            parts = [
                f"<p>{line.strip()}</p>"
                for part in parts
                for line in part.replace("<", "&lt;").splitlines()
                if line.strip()
            ]
        body = "".join(part.strip() for part in parts)
        chapter.body = re.sub(r"<pirate>.*?</pirate>", "", body, flags=re.S)
