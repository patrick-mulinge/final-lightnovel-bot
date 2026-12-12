# -*- coding: utf-8 -*-
"""Crawler for NovelBin.xyz using its runtime CDN discovered from the site."""

import json
import re
from curl_cffi import requests
from urllib.parse import urlparse

from lncrawl.core import Chapter, LegacyCrawler, SearchResult, Volume


class NovelbinxyzCrawler(LegacyCrawler):
    base_url = ["https://novelbin.xyz/"]
    can_search = True

    CDN_URL = "https://boxnovela.b-cdn.net"
    API_HEADERS = {
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://novelbin.xyz",
        "Referer": "https://novelbin.xyz/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site",
    }

    def _api_json(self, path):
        response = requests.get(
            f"{self.CDN_URL}/{path.lstrip('/')}",
            headers=self.API_HEADERS,
            impersonate="chrome",
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    def _cdn(self):
        try:
            page = self.get_response(self.scraper.origin).text
        except Exception:
            return self.CDN_URL
        match = re.search(r"https?://[^\"'\s]+\.b-cdn\.net", page)
        if not match:
            for script in re.findall(r'<script[^>]+src=[\"\']([^\"\']+)', page):
                text = self.get_response(self.absolute_url(script)).text
                match = re.search(r"https?://[^\"'\s]+\.b-cdn\.net", text)
                if match:
                    break
        return match.group(0).rstrip("/") if match else self.CDN_URL

    def search_novel(self, query):
        data = self._api_json("lists/web_search.json")
        for item in data if isinstance(data, list) else []:
            title = item.get("title", "")
            if query.casefold() in f"{title} {item.get('alternative_titles', '')}".casefold() and item.get("slug"):
                yield SearchResult(title=title, url=f"{self.scraper.origin.rstrip('/')}/novel/{item['slug']}")

    def read_novel_info(self):
        slug = urlparse(self.novel_url).path.rstrip("/").split("/")[-1]
        metadata = self._api_json(f"novel/{slug}.json")
        novel_id = metadata["id"]
        self.novel_title = metadata.get("title", "")
        self.novel_author = metadata.get("author", "")
        self.novel_synopsis = metadata.get("description", "")
        self.novel_cover = metadata.get("cover", "")
        self.volumes.append(Volume(id=1))
        chapters = self._api_json(f"chapters/{novel_id}.json")
        for position, item in enumerate(chapters if isinstance(chapters, list) else [], 1):
            index = item.get("index", item.get("tocIndex", item.get("id", position - 1)))
            self.chapters.append(
                Chapter(
                    id=position,
                    volume=1,
                    title=item.get("title", f"Chapter {position}"),
                    url=f"{self.CDN_URL}/read/{novel_id}/{index}.json",
                )
            )

    def download_chapter_body(self, chapter):
        response = requests.get(
            chapter.url,
            headers=self.API_HEADERS,
            impersonate="chrome",
            timeout=30,
        )
        response.raise_for_status()
        return response.json().get("content", "")
