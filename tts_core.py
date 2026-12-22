# -*- coding: utf-8 -*-
"""Text-to-speech for finished EPUBs.

Reads an EPUB, splits it into chapters and turns chapters into MP3 files with
Microsoft's online voices (the edge-tts package). The heavy work happens on
Microsoft's side, so this uses almost no CPU: it waits on the network.

No Telegram or database code lives here, so it can be tested alone.
"""
from __future__ import annotations

import asyncio
import os
import posixpath
import re
import zipfile
from typing import Callable, Dict, List, Optional
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

# Short names users can type. Anything that looks like a full voice name also works.
VOICES: Dict[str, str] = {
    "aria": "en-US-AriaNeural",
    "jenny": "en-US-JennyNeural",
    "michelle": "en-US-MichelleNeural",
    "guy": "en-US-GuyNeural",
    "christopher": "en-US-ChristopherNeural",
    "eric": "en-US-EricNeural",
    "sonia": "en-GB-SoniaNeural",
    "libby": "en-GB-LibbyNeural",
    "ryan": "en-GB-RyanNeural",
    "natasha": "en-AU-NatashaNeural",
    "william": "en-AU-WilliamNeural",
}
# Shown on the picker buttons.
VOICE_LABELS: Dict[str, str] = {
    "aria": "Aria · US woman", "jenny": "Jenny · US woman", "michelle": "Michelle · US woman",
    "guy": "Guy · US man", "christopher": "Christopher · US man", "eric": "Eric · US man",
    "sonia": "Sonia · UK woman", "libby": "Libby · UK woman", "ryan": "Ryan · UK man",
    "natasha": "Natasha · AU woman", "william": "William · AU man",
}
SAMPLE_TEXT = ("The mountain wind carried the scent of rain as she stepped through the old gate. "
               "Chapter one begins here.")
DEFAULT_VOICE = "aria"

CHUNK_CHARS = 2800          # one request per chunk; well under the service limit
MIN_CHAPTER_CHARS = 300     # shorter spine items are covers, tables of contents, notes
PARALLEL_CHUNKS = 2         # chunks of ONE chapter fetched together
CHUNK_RETRIES = 3

SPEECH_CHARS_PER_MIN = 900  # about 150 words a minute


class TTSError(Exception):
    pass


def resolve_voice(name: Optional[str]) -> Optional[str]:
    """Return the full voice name, or None if it is not a known short name or a full name."""
    key = (name or DEFAULT_VOICE).strip()
    if key.lower() in VOICES:
        return VOICES[key.lower()]
    if re.fullmatch(r"[a-z]{2,3}-[A-Z]{2}-[A-Za-z]+Neural", key):
        return key
    return None


# ----------------------------- EPUB reading -----------------------------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def read_epub_chapters(path: str) -> List[Dict[str, str]]:
    """Return [{"title", "text"}] in reading order. Raises TTSError for a bad file."""
    try:
        zf = zipfile.ZipFile(path)
    except Exception as error:
        raise TTSError("That file is not a valid EPUB.") from error
    with zf:
        try:
            container = ET.fromstring(zf.read("META-INF/container.xml"))
            opf_path = next(
                el.attrib["full-path"] for el in container.iter() if _local(el.tag) == "rootfile"
            )
            opf = ET.fromstring(zf.read(opf_path))
        except Exception as error:
            raise TTSError("That EPUB has no readable book index.") from error

        base = posixpath.dirname(opf_path)
        manifest: Dict[str, str] = {}
        for el in opf.iter():
            if _local(el.tag) == "item":
                manifest[el.attrib.get("id", "")] = el.attrib.get("href", "")
        order = [
            el.attrib.get("idref", "")
            for el in opf.iter()
            if _local(el.tag) == "itemref" and el.attrib.get("linear", "yes") != "no"
        ]

        chapters: List[Dict[str, str]] = []
        for idref in order:
            href = manifest.get(idref)
            if not href:
                continue
            name = posixpath.normpath(posixpath.join(base, href.split("#")[0]))
            try:
                raw = zf.read(name)
            except KeyError:
                continue
            soup = BeautifulSoup(raw, "html.parser")
            for junk in soup(["script", "style", "svg", "nav"]):
                junk.decompose()
            heading = soup.find(["h1", "h2", "h3"]) or soup.find("title")
            title = heading.get_text(" ", strip=True) if heading else ""
            lines = [
                line.strip()
                for line in soup.get_text("\n").splitlines()
                if line.strip()
            ]
            # The heading is spoken once, as the title, not again in the body.
            if lines and title and lines[0] == title:
                lines = lines[1:]
            text = "\n".join(lines)
            if len(text) < MIN_CHAPTER_CHARS:
                continue
            chapters.append({"title": title or f"Part {len(chapters) + 1}", "text": text})
    if not chapters:
        raise TTSError("No readable chapters were found in that EPUB.")
    return chapters


def book_title(path: str) -> str:
    try:
        with zipfile.ZipFile(path) as zf:
            container = ET.fromstring(zf.read("META-INF/container.xml"))
            opf_path = next(
                el.attrib["full-path"] for el in container.iter() if _local(el.tag) == "rootfile"
            )
            for el in ET.fromstring(zf.read(opf_path)).iter():
                if _local(el.tag) == "title" and (el.text or "").strip():
                    return el.text.strip()
    except Exception:
        pass
    return ""


# ----------------------------- speech -----------------------------

def clean_for_speech(text: str) -> str:
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[*_#~`^|<>\[\]{}\\]+", " ", text)   # markup that gets read out loud
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"(?m)^\s*[-=*~]{3,}\s*$", "", text)    # scene break lines
    return re.sub(r"\n{2,}", "\n", text).strip()


def split_text(text: str, limit: int = CHUNK_CHARS) -> List[str]:
    """Split on line, then sentence, then word, so no chunk ends mid-sentence if avoidable."""
    chunks: List[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current.strip():
            chunks.append(current.strip())
        current = ""

    pieces: List[str] = []
    for line in text.splitlines():
        if len(line) <= limit:
            pieces.append(line)
            continue
        for sentence in re.split(r"(?<=[.!?…])\s+", line):
            while len(sentence) > limit:
                cut = sentence.rfind(" ", 0, limit)
                cut = cut if cut > 0 else limit
                pieces.append(sentence[:cut])
                sentence = sentence[cut:].lstrip()
            pieces.append(sentence)
    for piece in pieces:
        if len(current) + len(piece) + 1 > limit:
            flush()
        current += piece + "\n"
    flush()
    return chunks


async def _synth_chunk(text: str, voice: str, rate: str) -> bytes:
    import edge_tts  # imported late: the module also loads where it is not installed

    last: Optional[Exception] = None
    for attempt in range(CHUNK_RETRIES):
        try:
            data = bytearray()
            async for part in edge_tts.Communicate(text, voice, rate=rate).stream():
                if part.get("type") == "audio":
                    data += part["data"]
            if data:
                return bytes(data)
            last = TTSError("The voice service returned no audio.")
        except Exception as error:  # network hiccups, throttling
            last = error
        await asyncio.sleep(2 * (attempt + 1))
    raise TTSError(f"The voice service failed: {last}")


async def synth_chapter(
    title: str,
    text: str,
    voice: str,
    out_path: str,
    rate: str = "+0%",
    should_stop: Optional[Callable[[], bool]] = None,
) -> int:
    """Write the chapter as an MP3. Returns the size in bytes."""
    body = clean_for_speech(text)
    spoken = [clean_for_speech(title)] if clean_for_speech(title) else []
    chunks = split_text("\n".join(spoken + [body]))
    if not chunks:
        raise TTSError("The chapter has no text to read.")

    sem = asyncio.Semaphore(PARALLEL_CHUNKS)

    async def one(chunk: str) -> bytes:
        async with sem:
            if should_stop and should_stop():
                raise TTSError("Stopped.")
            return await _synth_chunk(chunk, voice, rate)

    parts = await asyncio.gather(*(one(c) for c in chunks))
    tmp = out_path + ".part"
    with open(tmp, "wb") as fh:
        for part in parts:       # MP3 frames join cleanly one after another
            fh.write(part)
    os.replace(tmp, out_path)
    return os.path.getsize(out_path)


def estimate_minutes(text: str) -> int:
    return max(1, round(len(text) / SPEECH_CHARS_PER_MIN))
