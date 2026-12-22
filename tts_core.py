# -*- coding: utf-8 -*-
"""Text-to-speech for finished EPUBs.

Reads an EPUB, splits it into chapters and turns chapters into MP3 files with
Microsoft's online voices (the edge-tts package). The heavy work happens on
Microsoft's side, so this uses almost no CPU: it waits on the network.

No Telegram or database code lives here, so it can be tested alone.
"""
from __future__ import annotations

import asyncio
import json
import os
import posixpath
import re
import tempfile
import time
import zipfile
from typing import Callable, Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

# (short name, full neural name, button label), grouped into picker pages.
# Page 1 is the original set. Later pages are the "next" voices.
VOICE_PAGES: List[List[Tuple[str, str, str]]] = [
    [
        ("aria", "en-US-AriaNeural", "Aria · US woman"),
        ("jenny", "en-US-JennyNeural", "Jenny · US woman"),
        ("michelle", "en-US-MichelleNeural", "Michelle · US woman"),
        ("guy", "en-US-GuyNeural", "Guy · US man"),
        ("christopher", "en-US-ChristopherNeural", "Christopher · US man"),
        ("eric", "en-US-EricNeural", "Eric · US man"),
        ("sonia", "en-GB-SoniaNeural", "Sonia · UK woman"),
        ("libby", "en-GB-LibbyNeural", "Libby · UK woman"),
    ],
    [
        ("ryan", "en-GB-RyanNeural", "Ryan · UK man"),
        ("natasha", "en-AU-NatashaNeural", "Natasha · AU woman"),
        ("william", "en-AU-WilliamNeural", "William · AU man"),
        ("ava", "en-US-AvaNeural", "Ava · US woman"),
        ("emma", "en-US-EmmaNeural", "Emma · US woman"),
        ("andrew", "en-US-AndrewNeural", "Andrew · US man"),
        ("brian", "en-US-BrianNeural", "Brian · US man"),
        ("ana", "en-US-AnaNeural", "Ana · US girl"),
    ],
    [
        ("ashley", "en-US-AshleyNeural", "Ashley · US woman"),
        ("davis", "en-US-DavisNeural", "Davis · US man"),
        ("jane", "en-US-JaneNeural", "Jane · US woman"),
        ("jason", "en-US-JasonNeural", "Jason · US man"),
        ("nancy", "en-US-NancyNeural", "Nancy · US woman"),
        ("sara", "en-US-SaraNeural", "Sara · US woman"),
        ("tony", "en-US-TonyNeural", "Tony · US man"),
        ("roger", "en-US-RogerNeural", "Roger · US man"),
    ],
    [
        ("steffan", "en-US-SteffanNeural", "Steffan · US man"),
        ("thomas", "en-GB-ThomasNeural", "Thomas · UK man"),
        ("maisie", "en-GB-MaisieNeural", "Maisie · UK girl"),
        ("oliver", "en-GB-OliverNeural", "Oliver · UK man"),
        ("olivia", "en-GB-OliviaNeural", "Olivia · UK woman"),
        ("abbi", "en-GB-AbbiNeural", "Abbi · UK woman"),
        ("alfie", "en-GB-AlfieNeural", "Alfie · UK man"),
        ("bella", "en-GB-BellaNeural", "Bella · UK woman"),
    ],
    [
        ("elliot", "en-GB-ElliotNeural", "Elliot · UK man"),
        ("ethan", "en-GB-EthanNeural", "Ethan · UK man"),
        ("hollie", "en-GB-HollieNeural", "Hollie · UK woman"),
        ("noah", "en-GB-NoahNeural", "Noah · UK man"),
        ("clara", "en-CA-ClaraNeural", "Clara · CA woman"),
        ("liam", "en-CA-LiamNeural", "Liam · CA man"),
        ("emily", "en-IE-EmilyNeural", "Emily · IE woman"),
        ("connor", "en-IE-ConnorNeural", "Connor · IE man"),
    ],
    [
        ("neerja", "en-IN-NeerjaNeural", "Neerja · IN woman"),
        ("prabhat", "en-IN-PrabhatNeural", "Prabhat · IN man"),
        ("molly", "en-NZ-MollyNeural", "Molly · NZ woman"),
        ("mitchell", "en-NZ-MitchellNeural", "Mitchell · NZ man"),
    ],
]

VOICES: Dict[str, str] = {key: full for page in VOICE_PAGES for key, full, _label in page}
VOICE_LABELS: Dict[str, str] = {key: label for page in VOICE_PAGES for key, _full, label in page}
SAMPLE_TEXT = ("The mountain wind carried the scent of rain as she stepped through the old gate. "
               "Chapter one begins here.")
DEFAULT_VOICE = "aria"
VOICE_CACHE_TTL_SECONDS = 24 * 60 * 60
VOICE_CACHE_PATH = os.path.join(tempfile.gettempdir(), "tts_edge_voices_cache.json")

CHUNK_CHARS = 2800          # one request per chunk; well under the service limit
MIN_CHAPTER_CHARS = 300     # shorter spine items are covers, tables of contents, notes
PARALLEL_CHUNKS = 6         # chunks of ONE chapter fetched together. Kept low: Microsoft throttles one IP.
CHUNK_RETRIES = 3

SPEECH_CHARS_PER_MIN = 900  # about 150 words a minute


class TTSError(Exception):
    pass


async def list_voices() -> List[Dict[str, object]]:
    """Return Edge TTS voices, refreshing the on-disk cache every 24 hours."""
    cached: List[Dict[str, object]] = []
    cached_at = 0.0
    try:
        with open(VOICE_CACHE_PATH, encoding="utf-8") as cache_file:
            cache = json.load(cache_file)
        if isinstance(cache, dict):
            cached = cache.get("voices", [])
            cached_at = float(cache.get("cached_at", 0))
        if not isinstance(cached, list):
            cached = []
    except (OSError, ValueError, TypeError, AttributeError):
        pass

    if cached and time.time() - cached_at < VOICE_CACHE_TTL_SECONDS:
        return cached

    try:
        import edge_tts

        voices = await edge_tts.list_voices()
        if not isinstance(voices, list) or not voices:
            raise TTSError("The voice service returned an empty voice list.")
    except Exception as error:
        if cached:
            print(f"[TTS] voice refresh failed; using cached list: {error}")
            return cached
        raise TTSError(f"Could not load supported voices: {error}") from error

    try:
        with open(VOICE_CACHE_PATH, "w", encoding="utf-8") as cache_file:
            json.dump({"cached_at": time.time(), "voices": voices}, cache_file)
    except OSError as error:
        print(f"[TTS] voice cache write failed: {error}")
    return voices


def resolve_voice(name: Optional[str]) -> Optional[str]:
    """Return the full voice name, or None if it is not a known short name or a full name."""
    key = (name or "").strip()
    if not key:
        return VOICES[DEFAULT_VOICE]
    if key.lower() in VOICES:
        return VOICES[key.lower()]
    if re.fullmatch(r"[a-z]{2,3}-[A-Z]{2}-[A-Za-z]+Neural", key):
        return key
    return None


def first_words(text: str, n: int = 100) -> str:
    """First n words, cleaned the same way speech is cleaned."""
    words = re.findall(r"\S+", clean_for_speech(text or ""))
    return " ".join(words[: max(1, n)])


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


async def _synth_chunk(
    text: str,
    voice: str,
    rate: str,
    on_retry: Optional[Callable[[Exception], None]] = None,
) -> bytes:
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
            print(f"[TTS] retry: {last}")
            if on_retry:
                on_retry(last)
        except Exception as error:  # network hiccups, throttling
            last = error
            print(f"[TTS] retry: {error}")
            if on_retry:
                on_retry(error)
        await asyncio.sleep(2 * (attempt + 1))
    raise TTSError(f"The voice service failed: {last}")


async def synth_chapter(
    title: str,
    text: str,
    voice: str,
    out_path: str,
    rate: str = "+0%",
    should_stop: Optional[Callable[[], bool]] = None,
    on_retry: Optional[Callable[[Exception], None]] = None,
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
            return await _synth_chunk(chunk, voice, rate, on_retry)

    parts = await asyncio.gather(*(one(c) for c in chunks))
    tmp = out_path + ".part"
    with open(tmp, "wb") as fh:
        for part in parts:       # MP3 frames join cleanly one after another
            fh.write(part)
    os.replace(tmp, out_path)
    return os.path.getsize(out_path)


def append_mp3(part_path: str, dest_path: str) -> int:
    """Append one chapter MP3 onto a combined file. Returns the new size."""
    with open(dest_path, "ab") as dst, open(part_path, "rb") as src:
        while True:
            block = src.read(256 * 1024)
            if not block:
                break
            dst.write(block)
    return os.path.getsize(dest_path)


def estimate_minutes(text: str) -> int:
    return max(1, round(len(text) / SPEECH_CHARS_PER_MIN))
