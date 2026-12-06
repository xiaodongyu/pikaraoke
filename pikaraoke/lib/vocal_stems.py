"""Cached accompaniment for turning a lead vocal up or down.

The neural model runs once per file. Playback then mixes this flac with the
original: 100 is the untouched mix, 0 is the accompaniment alone.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil

from pikaraoke.lib.metadata_parser import youtube_id_suffix

_YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}")

# Lead-vocal model: accompaniment keeps the band and the backing singers.
# audio-separator downloads this into the model directory on first use.
KARAOKE_MODEL_FILENAME = "mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt"


def clamp_vocal_level(level: int) -> int:
    """Force a vocal slider value into 0..100."""
    return max(0, min(100, int(level)))


def stem_key(file_path: str) -> str:
    """Stable cache name for a song file.

    A YouTube id survives a rename. Anything else is hashed from the path.
    """
    suffix = youtube_id_suffix(file_path)
    if len(suffix) >= 11 and _YOUTUBE_ID.fullmatch(suffix[-11:]):
        return suffix[-11:]
    digest = hashlib.sha256(os.path.abspath(file_path).encode()).hexdigest()
    return digest[:16]


def pick_accompaniment(paths: list[str]) -> str | None:
    """Choose the stem that is the song without the lead vocal.

    A file that only contains the singer is never returned: mixing that back
    in would turn the vocal up instead of down.
    """

    def rank(path: str) -> int:
        name = os.path.basename(path).lower()
        if "instrumental" in name or "no vocal" in name or "no_vocal" in name:
            return 0
        if "karaoke" in name and "vocal" not in name:
            return 1
        if "vocal" in name:
            return 3
        return 2

    existing = [path for path in paths if path and os.path.isfile(path)]
    if not existing:
        return None
    best = min(existing, key=rank)
    if rank(best) >= 3:
        return None
    return best


class StemStore:
    """One accompaniment flac per song, reused until the source file changes."""

    def __init__(self, root: str) -> None:
        self.root = root

    def accompaniment_path(self, file_path: str) -> str:
        return os.path.join(self.root, stem_key(file_path) + ".flac")

    def _meta_path(self, file_path: str) -> str:
        return os.path.join(self.root, stem_key(file_path) + ".json")

    def ready(self, file_path: str) -> bool:
        """True when the cached flac still matches this file's size and mtime."""
        return self.ready_path(file_path) is not None

    def ready_path(self, file_path: str) -> str | None:
        """Path of a current accompaniment, or None when it must be rebuilt."""
        audio = self.accompaniment_path(file_path)
        meta = self._meta_path(file_path)
        if not os.path.isfile(audio) or not os.path.isfile(meta):
            return None
        try:
            stat = os.stat(file_path)
            with open(meta, encoding="utf-8") as handle:
                saved = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return None
        if saved.get("size") != stat.st_size or saved.get("mtime_ns") != stat.st_mtime_ns:
            return None
        return audio

    def commit(self, file_path: str, produced: str) -> str:
        """Store a finished accompaniment and remember which source it came from."""
        os.makedirs(self.root, exist_ok=True)
        dest = self.accompaniment_path(file_path)
        temporary = dest + ".partial"
        shutil.copyfile(produced, temporary)
        os.replace(temporary, dest)
        stat = os.stat(file_path)
        with open(self._meta_path(file_path), "w", encoding="utf-8") as handle:
            json.dump({"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}, handle)
        logging.info("Cached accompaniment for %s", file_path)
        return dest
