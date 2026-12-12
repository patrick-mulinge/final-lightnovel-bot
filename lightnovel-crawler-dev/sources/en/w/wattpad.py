# -*- coding: utf-8 -*-
"""Crawler for Wattpad."""

import logging
import re
from time import time
from urllib.parse import quote_plus, urlparse

from lncrawl.core import Chapter, LegacyCrawler, SearchResult
from lncrawl.exceptions import LNException

logger = logging.getLogger(__name__)


class WattpadCrawler(LegacyCrawler):
    base_url = ["https://www.wattpad.com/", "https://my.w.tt/"]
    can_search = True

    def initialize(self):
        self.scraper.origin = "https://www.wattpad.com/"

    def search_novel(self, query):
        fields = "stories(id,title,description,url,user(name),cover,numParts)"
        url = f"{self.scraper.origin}v4/search/stories/?query={quote_plus(query)}&limit=10&fields={quote_plus(fields)}"
        for story in self.get_response(url).json().get("stories", []):
            if story.get("id") and story.get("title"):
                yield SearchResult(title=story["title"], url=f"{self.scraper.origin}{story['id']}-{story.get('title', '').lower().replace(' ', '-')}", author=(story.get("user") or {}).get("name", ""))

    def login(self, username_or_email: str, password_or_token: str) -> None:
        resp = self.submit_form(f"{self.scraper.origin}login?nextUrl=/home", data={"username": username_or_email, "password": password_or_token})
        auth = re.findall(r"wattpad\.apiAuthKey = '([^']+)'", resp.text)
        if not auth:
            raise LNException("Failed to login")
        self.set_header("authorization", auth[0])

    def read_novel_info(self):
        match = re.search(r"(\d+)", self.novel_url)
        if not match:
            raise LNException("No story ID found")
        data = self.get_response(f"{self.scraper.origin}api/v3/stories/{match.group()}").json()
        self.novel_title = data["title"]
        self.novel_cover = self.absolute_url(data["cover"])
        self.novel_author = data["user"]["name"]
        self.novel_synopsis = data.get("description", "")
        for part in data["parts"]:
            self.chapters.append(Chapter(id=len(self.chapters) + 1, url=self.absolute_url(part["url"]), title=part["title"]))

    def download_chapter_body(self, chapter):
        chapter_id = urlparse(chapter["url"]).path.split("-")[0].strip("/")
        data = self.get_response(f"{self.scraper.origin}v4/parts/{chapter_id}?fields=id,title,pages,text_url&_={int(time() * 1000)}").json()
        chapter["title"] = data["title"]
        text = self.get_response(data["text_url"]["text"]).content.decode("utf8")
        return re.sub(r'data-p-id="[a-f0-9]+"', "", text)
