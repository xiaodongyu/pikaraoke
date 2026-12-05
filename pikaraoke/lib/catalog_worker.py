"""Background lookup of songbook credits for songs already on disk.

One song at a time, and never on the playback path. A filename draft is written
first so the song can be found by the names in its filename while the lookup
is still waiting.
"""

from __future__ import annotations

import logging
import threading

from pikaraoke.lib.catalog_lookup import lookup_song
from pikaraoke.lib.karaoke_database import KaraokeDatabase


class CatalogWorker:
    """Fills pending songbook rows from Wikidata and MusicBrainz."""

    def __init__(self, db: KaraokeDatabase, lookup=lookup_song) -> None:
        self._db = db
        self._lookup = lookup
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the daemon thread. A second call does nothing."""
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="catalog-lookup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the thread to leave. In-flight HTTP is not cancelled."""
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            worked = self.run_once()
            self._stop.wait(1 if worked else 5)

    def run_once(self) -> bool:
        """Draft any new files, then look up one pending song.

        Returns True when there was something to do, so the loop can pause
        briefly instead of spinning.
        """
        drafted = self._db.backfill_catalog_drafts()
        pending = self._db.next_catalog_lookup()
        if pending is None:
            return drafted > 0
        title = pending["title"]
        try:
            hit = self._lookup(title, pending["performers"])
        except Exception:
            # A dead network has to leave the draft in place and try later.
            logging.exception("Catalog lookup failed for %s", pending["file_path"])
            self._db.mark_catalog_lookup(pending["file_path"], "error")
            return True
        if hit is None:
            self._db.mark_catalog_lookup(pending["file_path"], "unmatched")
        else:
            self._db.apply_catalog_hit(pending["file_path"], hit)
        return True
