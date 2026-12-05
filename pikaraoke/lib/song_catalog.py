"""Filename drafts and comparison keys for the local songbook.

A song enters the book when its file lands in the library. The filename is the
first draft; a later lookup may fill lyricist, composer and a show, and a hand
edit wins over both. Nothing here talks to the network.
"""

from __future__ import annotations

import os
import re

from pypinyin import Style, lazy_pinyin

from pikaraoke.lib.metadata_parser import (
    normalize_for_comparison,
    remove_accents,
    youtube_id_suffix,
)

# Parenthetical production notes, not part of the title or the singers' names.
_NOISE_PAREN = re.compile(
    r"[（(][^)）]*(?:伴奏|卡拉|karaoke|ktv|diy|字幕|instrumental|official|lyrics?)[^)）]*[)）]",
    re.IGNORECASE,
)
_SPACED_HYPHEN = re.compile(r"\s+[\-–—－]\s+")
_BARE_HYPHEN = re.compile(r"[\-–—－]")
_ARTIST_SPLIT = re.compile(r"\s*[+＋&＆、/／]\s*")
_CJK = re.compile(r"[\u3400-\u9fff]")
_NAME_SPLIT = re.compile(r"[,，、;；\n]+")
# A trailing token that is a format note, not the title, once the name was split.
_TRAILING_NOTE = re.compile(
    r"^(?:karaoke|karaok[eê]|伴奏版?|instrumental|lyrics?|official video)$",
    re.IGNORECASE,
)


def pinyin_key(text: str) -> str:
    """Fold a name so 李富兴 and 李富興 compare equal, and Latin is kept."""
    pieces = lazy_pinyin(text, style=Style.NORMAL)
    return normalize_for_comparison("".join(pieces))


def text_key(text: str) -> str:
    """Punctuation-folded key of the characters as written."""
    return normalize_for_comparison(remove_accents(text))


def title_initial(text: str) -> str:
    """Alpha-bar slot for a title or a name: a pinyin letter, or 'numeric'."""
    stripped = text.strip()
    if not stripped:
        return "numeric"
    first = lazy_pinyin(stripped[0], style=Style.FIRST_LETTER)
    letter = (first[0] if first else "")[:1].lower()
    if len(letter) == 1 and letter.isascii() and letter.isalpha():
        return letter
    return "numeric"


def keys_match(left: str, right: str) -> bool:
    """True when two pinyin keys are the same name, not a shared syllable."""
    if not left or not right:
        return False
    if left == right:
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    return len(shorter) >= 4 and shorter in longer


def titles_match(wanted: str, found: str) -> bool:
    """True when a lookup result is the song the filename named."""
    return keys_match(pinyin_key(wanted), pinyin_key(found))


def people_overlap(left: list[str], right: list[str]) -> bool:
    """True when the two credit lists share one person."""
    found = [pinyin_key(name) for name in right]
    return any(keys_match(pinyin_key(name), other) for name in left for other in found)


def split_names(text: str) -> list[str]:
    """Names typed into one box, separated by commas or new lines."""
    return [part.strip() for part in _NAME_SPLIT.split(text) if part.strip()]


def draft_from_filename(file_path: str) -> tuple[str, list[str]]:
    """Title and original artists guessed from a downloaded filename.

    Chinese karaoke files put the singers before a hyphen and the title after
    it (`李翊君+李富興-萍聚`). A spaced hyphen keeps a Latin band name intact
    (`AC-DC - Highway to Hell`). With no hyphen the whole stem is the title.
    """
    stem = os.path.splitext(os.path.basename(file_path))[0]
    suffix = youtube_id_suffix(file_path)
    if suffix:
        stem = stem[: -len(suffix)]
    stem = _NOISE_PAREN.sub(" ", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" -–—－")
    if not stem:
        return "", []

    if _SPACED_HYPHEN.search(stem):
        parts = [part.strip() for part in _SPACED_HYPHEN.split(stem) if part.strip()]
    elif _CJK.search(stem) and _BARE_HYPHEN.search(stem):
        # The title follows the last hyphen; singers sit in front of the first.
        bits = [part.strip() for part in _BARE_HYPHEN.split(stem) if part.strip()]
        parts = [bits[0], bits[-1]] if len(bits) >= 2 else bits
    else:
        parts = [stem]

    parts = [part.strip() for part in parts if part.strip()]
    while len(parts) > 1 and _TRAILING_NOTE.match(parts[-1]):
        parts.pop()
    if len(parts) >= 2:
        artists = [name for name in _ARTIST_SPLIT.split(parts[0]) if name.strip()]
        title = parts[-1].strip()
        if title and artists:
            return title, artists
    return parts[0] if parts else stem, []
