# -*- coding: utf-8 -*-
import logging
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from lncrawl.core import Chapter, LegacyCrawler, Volume

logger = logging.getLogger(__name__)


class InfiniteNovelTranslations(LegacyCrawler):
    base_url = "https://infinitenoveltranslations.net/"

    def _api_items(self, endpoint, params=None):
        response = self.get_response(self.absolute_url(endpoint), params=params)
        if response.status_code != 200:
            return []
        try:
            data = response.json()
        except ValueError:
            logger.debug("WordPress API returned a verification page: %s", endpoint)
            return []
        return data if isinstance(data, list) else [data]

    def _api_content(self, url):
        slug = urlparse(url).path.rstrip("/").split("/")[-1]
        for post_type in ("posts", "pages"):
            items = self._api_items(f"wp-json/wp/v2/{post_type}", {"slug": slug})
            if items:
                return items[0].get("content", {}).get("rendered", "")
        return ""

    def read_novel_info(self):
        logger.debug("Visiting %s", self.novel_url)
        api_items = self._api_items(
            "wp-json/wp/v2/posts", {"slug": "records-of-chronos-wars"}
        )
        api_content = api_items[0].get("content", {}).get("rendered", "") if api_items else ""
        api_title = api_items[0].get("title", {}).get("rendered", "") if api_items else ""
        soup = BeautifulSoup(api_content, "html.parser") if api_content else self.get_soup(self.novel_url)

        title = soup.select_one("h1.entry-title, .entry-title")
        if title is None:
            title = soup.find("h1")
        self.novel_title = (
            BeautifulSoup(api_title, "html.parser").get_text(" ", strip=True)
            if api_title
            else title.get_text(" ", strip=True) if title else ""
        )
        logger.info("Novel title: %s", self.novel_title)

        possible_image = soup.select_one("div.entry-content p img")
        if possible_image:
            self.novel_cover = self.absolute_url(possible_image["src"])
        logger.info("Novel cover: %s", self.novel_cover)

        self.novel_author = "Infinite Novel Translations"
        logger.info("Novel author: %s", self.novel_author)

        # The catalogue contains chapter links grouped under volume paths.
        chapters = soup.select('a[href*="/records-of-chronos-wars/volume-"]')
        seen = set()
        for a in chapters:
            if a["href"] in seen:
                continue
            seen.add(a["href"])
            chap_id = len(self.chapters) + 1
            match = re.search(r"/volume-(\d+)/", a["href"])
            vol_id = int(match.group(1)) if match else 1
            if len(self.volumes) < vol_id:
                self.volumes.append(Volume(id=vol_id, title="Volume %d" % vol_id))
            self.chapters.append(
                Chapter(
                    id=chap_id,
                    volume=vol_id,
                    url=self.absolute_url(a["href"]),
                    title=a.text.strip() or ("Chapter %d" % chap_id),
                )
            )

    def download_chapter_body(self, chapter):
        api_content = self._api_content(chapter["url"])
        soup = BeautifulSoup(api_content, "html.parser") if api_content else self.get_soup(chapter["url"])

        body_parts = soup.select_one("div.entry-content")

        # Remoeves Nav Button from top and bottom of chapters.
        for content in body_parts.select("p"):
            for bad in ["Next Chapter –>", " | ", "Glossary", "Next Chapter –&gt;"]:
                if bad in content.text:
                    content.extract()

        return self.cleaner.extract_contents(body_parts)
