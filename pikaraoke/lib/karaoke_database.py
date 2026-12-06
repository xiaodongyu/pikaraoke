"""SQLite database layer for persistent song library storage."""

import os
import sqlite3
import threading

from pikaraoke.lib.get_platform import get_data_directory
from pikaraoke.lib.song_catalog import draft_from_filename, pinyin_key, text_key, title_initial


def _unique_names(names: list[str]) -> list[str]:
    """Drop blanks and repeated names, keeping the first spelling."""
    seen: set[str] = set()
    unique: list[str] = []
    for name in names:
        cleaned = name.strip()
        key = text_key(cleaned)
        if not cleaned or key in seen:
            continue
        seen.add(key)
        unique.append(cleaned)
    return unique


# Bump when the schema changes and add a branch to _migrate().
_SCHEMA_VERSION = 5

_SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS songs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT UNIQUE NOT NULL,
    youtube_id TEXT,
    format TEXT NOT NULL,
    -- Whole seconds, from the container header; NULL until a file is probed.
    duration INTEGER,
    artist TEXT,
    title TEXT,
    variant TEXT,
    year INTEGER,
    genre TEXT,
    -- Detected from the audio in a future update: "A", "F#m".
    musical_key TEXT,
    -- Which track of a multi-track file is the backing track; NULL for the
    -- file's default.
    audio_track INTEGER,
    -- "left" or "right" when the other side carries the vocals; NULL for stereo.
    audio_channel TEXT,
    -- Measured once, so playback can be levelled without analysing it live.
    loudness_lufs REAL,
    metadata_status TEXT DEFAULT 'pending',
    enrichment_attempts INTEGER DEFAULT 0,
    last_enrichment_attempt TEXT,
    -- Disposable: cleared whenever suggestions are re-run, unlike the durable
    -- year/genre above. suggested_score is the API's 0-100 match confidence.
    suggested_genre TEXT,
    suggested_year INTEGER,
    suggested_score INTEGER,
    -- Storefront the suggestions came from, so a country change re-enriches
    -- only the rows matched against a different one.
    metadata_country TEXT,
    -- Songbook fields. title_source is NULL until a filename draft is written,
    -- then filename, wikidata, musicbrainz, or manual. manual is never replaced.
    catalog_title TEXT,
    catalog_title_key TEXT,
    catalog_title_pinyin TEXT,
    title_initial TEXT,
    title_source TEXT,
    -- pending, matched, unmatched, or error. error is retried a few times.
    catalog_lookup TEXT,
    catalog_lookup_attempts INTEGER DEFAULT 0,
    -- 100 plays the original mix. 0 is accompaniment only. Remembered per file.
    vocal_level INTEGER NOT NULL DEFAULT 100,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_youtube_id ON songs(youtube_id);
CREATE INDEX IF NOT EXISTS idx_artist ON songs(artist);
CREATE INDEX IF NOT EXISTS idx_title ON songs(title);
CREATE INDEX IF NOT EXISTS idx_metadata_status ON songs(metadata_status);
CREATE INDEX IF NOT EXISTS idx_catalog_lookup ON songs(catalog_lookup);

-- One person can hold several roles, and one song can have several people.
-- name_key and name_pinyin are what search compares; name is what is shown.
CREATE TABLE IF NOT EXISTS song_credits (
    song_id INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    name_pinyin TEXT NOT NULL,
    initial TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (song_id, role, name_key)
);

CREATE INDEX IF NOT EXISTS idx_credits_role ON song_credits(role, name_key);

CREATE TABLE IF NOT EXISTS song_works (
    song_id INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    name_pinyin TEXT NOT NULL,
    initial TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (song_id, name_key)
);

CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Timestamps are stored UTC (CURRENT_TIMESTAMP) and converted to local time on
-- read. Storing UTC keeps ordering correct across a daylight-saving rollback,
-- which local wall-clock times would not.
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid TEXT UNIQUE NOT NULL,
    name TEXT,
    started_at TEXT DEFAULT CURRENT_TIMESTAMP,
    ended_at TEXT
);

-- NOCASE so "Mike" and "mike" are one singer.
CREATE TABLE IF NOT EXISTS singers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    -- Optional name-lock hash, NULL until a singer protects their name; unused yet.
    secret_hash TEXT,
    -- A tombstone: the surviving singer's id once an admin merges this name
    -- away, NULL on a live singer. Kept rather than deleted so a device still on
    -- the old name is told to re-name rather than silently re-forking a row.
    -- ON DELETE CASCADE: deleting the survivor sweeps its redirect tombstones,
    -- which point nowhere once it is gone (a device on the old name re-forks).
    merged_into INTEGER REFERENCES singers(id) ON DELETE CASCADE,
    -- Relative path to an uploaded avatar; NULL until set. Reserved here, written
    -- only once avatars land behind the name lock (never on an unprotected name).
    avatar_path TEXT
);

-- Three ways of saying "which song", each for a different job:
--   song_id     the live link, for joining to current metadata. Goes NULL when
--               the song is deleted, and a re-added copy gets a fresh id, so
--               this is only ever a join -- never an identity.
--   youtube_id  the durable identity, a property of the video rather than of
--               the row or the file, so it survives rename, move, delete and
--               re-download. NULL for local rips, which have no such id.
--   song_title  the identity of last resort, and what the log displays. Kept
--               current through renames (PlayHistoryManager subscribes to
--               song_renamed) so a local rip stays one song in the rankings,
--               but never rewritten by a title-tidy toggle, which is a display
--               preference rather than a correction.
-- Reporting keys on COALESCE(youtube_id, song_title) -- see _SONG_KEY.
--
-- ended_at is NULL only while the song is actually playing, so the three states
-- (playing / played through / ended early) live in the row rather than in a
-- manager's memory, and survive a restart.
CREATE TABLE IF NOT EXISTS plays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    song_id INTEGER,
    youtube_id TEXT,
    song_title TEXT NOT NULL,
    performer TEXT NOT NULL,
    -- Written for every play (record_play resolves the singer, backfill fills
    -- rows from before singers existed); every report joins singers on it.
    singer_id INTEGER,
    -- The shift the singer settled on, not the key the song is in: that is
    -- songs.musical_key. Written when the play ends, because it can change
    -- while the song runs.
    semitones INTEGER DEFAULT 0,
    played_at TEXT DEFAULT CURRENT_TIMESTAMP,
    ended_at TEXT,
    completed INTEGER DEFAULT 0,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (song_id) REFERENCES songs(id) ON DELETE SET NULL,
    -- No ON DELETE: a singer with plays cannot be deleted.
    FOREIGN KEY (singer_id) REFERENCES singers(id)
);

-- Composite rather than session_id alone: the play log filters by session and
-- orders by played_at, and one index serving both avoids a sort per page. The
-- leftmost prefix still covers the session_id lookups on its own.
CREATE INDEX IF NOT EXISTS idx_plays_session_played_at ON plays(session_id, played_at);
CREATE INDEX IF NOT EXISTS idx_plays_played_at ON plays(played_at);
-- Performer queries now join singers on singer_id, so nothing reads through a
-- performer index any more. Dropped here rather than merely uncreated, so an
-- upgraded database stops paying to maintain it on every play.
DROP INDEX IF EXISTS idx_plays_performer;
-- Foreign keys are enforced, so SQLite scans for referencing plays on every
-- song delete. Without this, a library sync that drops songs scans the whole
-- plays table once per deleted row.
CREATE INDEX IF NOT EXISTS idx_plays_song ON plays(song_id);
-- Likewise for a singer delete.
CREATE INDEX IF NOT EXISTS idx_plays_singer ON plays(singer_id);

-- One row per (singer, song): what this singer has saved about it. The same
-- three ways of naming a song as plays, for the same reasons -- song_id the
-- live link, youtube_id the durable identity, song_title the label of last
-- resort, kept current through renames (SingerManager subscribes to
-- song_renamed). Either a star or a saved key creates the row.
CREATE TABLE IF NOT EXISTS singer_songs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    singer_id INTEGER NOT NULL,
    song_id INTEGER,
    youtube_id TEXT,
    song_title TEXT NOT NULL,
    -- Starred: the singer marked this a favourite. One preference, not the
    -- row's only reason to exist.
    starred INTEGER NOT NULL DEFAULT 0,
    -- Saved key: the shift this singer wants this song in. NULL = none saved.
    -- Present but unwritten until a pitch UI exists, as plays.singer_id shipped.
    semitones INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (singer_id) REFERENCES singers(id) ON DELETE CASCADE,
    FOREIGN KEY (song_id) REFERENCES songs(id) ON DELETE SET NULL
);
-- Identity, not row: a second star on the same song is an upsert, keyed the
-- way _SONG_KEY groups plays so a youtube song is one favourite across its
-- redownloads and a local rip one across renames.
CREATE UNIQUE INDEX IF NOT EXISTS idx_singer_songs_identity
    ON singer_songs(singer_id, COALESCE('y:' || youtube_id, 't:' || LOWER(song_title)));
-- As idx_plays_song: foreign keys are enforced, so a library sync that drops a
-- song would otherwise scan this table once per deleted row.
CREATE INDEX IF NOT EXISTS idx_singer_songs_song ON singer_songs(song_id);

-- Singer-level preferences as key/value, the shape the metadata table already
-- uses for the same open-ended reason. Created here; first written in stage E
-- (a saved language), so nothing reads it yet.
CREATE TABLE IF NOT EXISTS singer_preferences (
    singer_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    value TEXT,
    PRIMARY KEY (singer_id, key),
    FOREIGN KEY (singer_id) REFERENCES singers(id) ON DELETE CASCADE
);
"""


class KaraokeDatabase:
    """Persistent song library backed by SQLite.

    Pure data layer with no filesystem operations. All paths are stored as
    native OS strings (str(path), never as_posix()).
    """

    def __init__(self, db_path: str | None = None) -> None:
        if db_path is None:
            db_path = os.path.join(get_data_directory(), "pikaraoke.db")
        self._db_path = db_path
        # All operations (including reads) share a single connection, so the
        # lock is required for thread safety -- Python's sqlite3.Connection is
        # not thread-safe even with check_same_thread=False. WAL mode benefits
        # crash recovery and write performance; Python-level read concurrency
        # would require separate connections per reader.
        self._lock = threading.Lock()
        self._conn = self._connect()
        self._create_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # Per-connection, not persisted in the file, so it cannot live in _SCHEMA.
        # Without it the ON DELETE clauses on `plays` are parsed and ignored.
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _create_schema(self) -> None:
        # user_version 0 is a fresh DB: no table to alter, just run the schema.
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version and version < _SCHEMA_VERSION:
            self._migrate(version)
        self._conn.executescript(_SCHEMA)
        with self._conn:
            # Never a literal: re-stamping the old version would re-run the
            # migration and crash on the next launch.
            self._conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _migrate(self, from_version: int) -> None:
        """Add columns to an existing database, preserving its rows.

        The songs table shipped in 1.20.0 as version 1, and CREATE TABLE IF NOT
        EXISTS is a no-op once it exists, so new columns need ALTER TABLE.
        """
        with self._conn:
            if from_version < 2:
                for table, column, coltype in (
                    ("songs", "suggested_genre", "TEXT"),
                    ("songs", "suggested_year", "INTEGER"),
                    ("songs", "suggested_score", "INTEGER"),
                    ("songs", "metadata_country", "TEXT"),
                    ("songs", "musical_key", "TEXT"),
                    ("songs", "audio_track", "INTEGER"),
                    ("songs", "audio_channel", "TEXT"),
                    ("songs", "loudness_lufs", "REAL"),
                    ("songs", "duration", "INTEGER"),
                    ("plays", "semitones", "INTEGER DEFAULT 0"),
                    # singers is created after this; the reference resolves on write.
                    ("plays", "singer_id", "INTEGER REFERENCES singers(id)"),
                ):
                    # 1.20.0 stamped version 1 before `plays` existed, so a
                    # database can report 1 and not have the table. _SCHEMA
                    # creates it complete straight after this runs.
                    if not self._table_exists(table):
                        continue
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")
            if from_version < 3:
                # The merge tombstone and the reserved avatar path. A v1 database
                # has no singers table yet; _SCHEMA below creates it complete, so
                # only a v2 upgrade alters.
                if self._table_exists("singers"):
                    self._conn.execute(
                        "ALTER TABLE singers ADD COLUMN merged_into INTEGER "
                        "REFERENCES singers(id) ON DELETE CASCADE"
                    )
                    self._conn.execute("ALTER TABLE singers ADD COLUMN avatar_path TEXT")
            if from_version < 4 and self._table_exists("songs"):
                for column, coltype in (
                    ("catalog_title", "TEXT"),
                    ("catalog_title_key", "TEXT"),
                    ("catalog_title_pinyin", "TEXT"),
                    ("title_initial", "TEXT"),
                    ("title_source", "TEXT"),
                    ("catalog_lookup", "TEXT"),
                    ("catalog_lookup_attempts", "INTEGER DEFAULT 0"),
                ):
                    self._conn.execute(f"ALTER TABLE songs ADD COLUMN {column} {coltype}")
            if from_version < 5 and self._table_exists("songs"):
                self._conn.execute(
                    "ALTER TABLE songs ADD COLUMN vocal_level INTEGER NOT NULL DEFAULT 100"
                )

    def _table_exists(self, name: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def get_all_song_paths(self) -> list[str]:
        """Return all song file paths (unsorted; SongList handles sort order)."""
        with self._lock:
            rows = self._conn.execute("SELECT file_path FROM songs").fetchall()
            return [row[0] for row in rows]

    def get_song_count(self) -> int:
        """Return the total number of songs in the library."""
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0]

    def get_format(self, file_path: str) -> str | None:
        """Return the format string for a song, or None if not found."""
        with self._lock:
            row = self._conn.execute(
                "SELECT format FROM songs WHERE file_path = ?", (file_path,)
            ).fetchone()
            return row[0] if row else None

    def get_duration(self, file_path: str) -> int | None:
        """Return a song's stored duration in seconds, or None if unset or absent.

        Lets a caller skip the probe for a row already filled, so a downloaded
        song is not re-probed when it is then auto-queued.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT duration FROM songs WHERE file_path = ?", (file_path,)
            ).fetchone()
            return row[0] if row else None

    def get_song_identity(self, file_path: str) -> tuple[int | None, str | None]:
        """Return (song_id, youtube_id) for a path, both None if not found.

        One lookup rather than two: a play records both -- the id as the live
        link to current metadata, the YouTube id as the identity that outlives
        the song being renamed or removed.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT id, youtube_id FROM songs WHERE file_path = ?", (file_path,)
            ).fetchone()
            return (row[0], row[1]) if row else (None, None)

    def get_paths_by_youtube_ids(self, youtube_ids: list[str]) -> dict[str, str]:
        """Map YouTube IDs to local file paths for those already in the library.

        One indexed query per search page rather than one per result.
        """
        if not youtube_ids:
            return {}
        placeholders = ",".join("?" * len(youtube_ids))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT youtube_id, file_path FROM songs WHERE youtube_id IN ({placeholders})",
                tuple(youtube_ids),
            ).fetchall()
        return {row[0]: row[1] for row in rows}

    # ------------------------------------------------------------------
    # Batch write operations (used by LibraryScanner)
    # ------------------------------------------------------------------

    def insert_songs(self, songs: list[dict]) -> None:
        """Batch-insert song records. Silently ignores duplicate file_paths."""
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT OR IGNORE INTO songs (file_path, youtube_id, format)
                VALUES (:file_path, :youtube_id, :format)
                """,
                songs,
            )
            self._ensure_drafts_unlocked([song["file_path"] for song in songs])

    def update_paths(self, moves: list[tuple[str, str]]) -> None:
        """Batch-update file paths for moved songs.

        Args:
            moves: List of (old_path, new_path) tuples.
        """
        with self._lock, self._conn:
            self._conn.executemany(
                "UPDATE songs SET file_path = ?, updated_at = CURRENT_TIMESTAMP WHERE file_path = ?",
                [(new, old) for old, new in moves],
            )

    def delete_by_paths(self, file_paths: list[str]) -> None:
        """Batch-delete songs by file path."""
        with self._lock, self._conn:
            self._conn.executemany(
                "DELETE FROM songs WHERE file_path = ?",
                [(p,) for p in file_paths],
            )

    def apply_scan_diff(
        self,
        moves: list[tuple[str, str]],
        inserts: list[dict],
        deletes: list[str],
    ) -> None:
        """Apply a complete scan diff atomically in a single transaction."""
        with self._lock, self._conn:
            if moves:
                self._conn.executemany(
                    "UPDATE songs SET file_path = ?, updated_at = CURRENT_TIMESTAMP WHERE file_path = ?",
                    [(new, old) for old, new in moves],
                )
            if inserts:
                self._conn.executemany(
                    """
                    INSERT OR IGNORE INTO songs (file_path, youtube_id, format)
                    VALUES (:file_path, :youtube_id, :format)
                    """,
                    inserts,
                )
                self._ensure_drafts_unlocked([song["file_path"] for song in inserts])
            if deletes:
                self._conn.executemany(
                    "DELETE FROM songs WHERE file_path = ?",
                    [(p,) for p in deletes],
                )

    # ------------------------------------------------------------------
    # Single-record write operations (delegate to batch methods)
    # ------------------------------------------------------------------

    def delete_by_path(self, file_path: str) -> None:
        """Delete a single song by file path (UI-triggered delete)."""
        self.delete_by_paths([file_path])

    def update_path(self, old_path: str, new_path: str) -> None:
        """Update a single song's file path (UI-triggered rename)."""
        self.update_paths([(old_path, new_path)])

    def get_vocal_level(self, file_path: str) -> int:
        """How much of the original lead vocal to keep, 0-100. Missing rows are 100."""
        with self._lock:
            row = self._conn.execute(
                "SELECT vocal_level FROM songs WHERE file_path = ?", (file_path,)
            ).fetchone()
            if row is None or row[0] is None:
                return 100
            return max(0, min(100, int(row[0])))

    def set_vocal_level(self, file_path: str, level: int) -> bool:
        """Remember a lead-vocal level for one file. False when the song is unknown."""
        clamped = max(0, min(100, int(level)))
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE songs SET vocal_level = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE file_path = ?",
                (clamped, file_path),
            )
            return cursor.rowcount > 0

    def set_duration(self, file_path: str, seconds: float) -> None:
        """Store a duration in whole seconds, only if the row has none yet.

        The NULL guard lives here so the several sources that fill a row never
        race each other over the same value. Rounded like file_resolver.
        """
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE songs SET duration = ? WHERE file_path = ? AND duration IS NULL",
                (round(seconds), file_path),
            )

    # ------------------------------------------------------------------
    # Songbook. A row is born with a filename draft; lookup and hand edits
    # replace the parts they own. title_source 'manual' is left alone.
    # ------------------------------------------------------------------

    def backfill_catalog_drafts(self) -> int:
        """Write filename drafts for songs that have never had one.

        Returns how many drafts were written.
        """
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT file_path FROM songs WHERE title_source IS NULL"
            ).fetchall()
            paths = [row[0] for row in rows]
            self._ensure_drafts_unlocked(paths)
            return len(paths)

    def next_catalog_lookup(self) -> dict | None:
        """One song whose draft is still waiting on a lookup, or None."""
        with self._lock:
            row = self._conn.execute("""
                SELECT id, file_path, catalog_title FROM songs
                WHERE catalog_lookup = 'pending'
                   OR (catalog_lookup = 'error' AND catalog_lookup_attempts < 3)
                ORDER BY id
                LIMIT 1
                """).fetchone()
            if row is None:
                return None
            performers = self._conn.execute(
                "SELECT name FROM song_credits WHERE song_id = ? AND role = 'performer'",
                (row["id"],),
            ).fetchall()
        return {
            "file_path": row["file_path"],
            "title": row["catalog_title"] or "",
            "performers": [item["name"] for item in performers],
        }

    def mark_catalog_lookup(self, file_path: str, status: str) -> None:
        """Record that a lookup matched nothing, or failed and may be retried."""
        with self._lock, self._conn:
            if status == "error":
                self._conn.execute(
                    """
                    UPDATE songs
                    SET catalog_lookup = CASE
                            WHEN COALESCE(catalog_lookup_attempts, 0) + 1 >= 3 THEN 'unmatched'
                            ELSE 'error'
                        END,
                        catalog_lookup_attempts = COALESCE(catalog_lookup_attempts, 0) + 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE file_path = ?
                    """,
                    (file_path,),
                )
                return
            self._conn.execute(
                """
                UPDATE songs
                SET catalog_lookup = ?, updated_at = CURRENT_TIMESTAMP
                WHERE file_path = ?
                """,
                (status, file_path),
            )

    def apply_catalog_hit(self, file_path: str, hit) -> None:
        """Write a lookup result over filename drafts, leaving manual edits."""
        with self._lock, self._conn:
            row = self._song_row_unlocked(file_path)
            if row is None:
                return
            song_id = row["id"]
            if row["title_source"] != "manual" and hit.title:
                self._set_title_unlocked(song_id, hit.title, hit.source)
            self._replace_role_unlocked(song_id, "performer", hit.performers, hit.source)
            self._replace_role_unlocked(song_id, "lyricist", hit.lyricists, hit.source)
            self._replace_role_unlocked(song_id, "composer", hit.composers, hit.source)
            self._replace_works_unlocked(song_id, hit.works, hit.source)
            self._conn.execute(
                """
                UPDATE songs
                SET catalog_lookup = 'matched', catalog_lookup_attempts = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (song_id,),
            )

    def save_catalog_manual(
        self,
        file_path: str,
        title: str,
        performers: list[str],
        lyricists: list[str],
        composers: list[str],
        work: str,
    ) -> bool:
        """Store a hand edit and stop later lookups from replacing it.

        Returns False when the file is not a song in the library.
        """
        with self._lock, self._conn:
            row = self._song_row_unlocked(file_path)
            if row is None:
                return False
            song_id = row["id"]
            self._set_title_unlocked(song_id, title, "manual")
            for role, names in (
                ("performer", performers),
                ("lyricist", lyricists),
                ("composer", composers),
            ):
                self._conn.execute(
                    "DELETE FROM song_credits WHERE song_id = ? AND role = ?",
                    (song_id, role),
                )
                self._insert_credits_unlocked(song_id, role, names, "manual")
            self._conn.execute("DELETE FROM song_works WHERE song_id = ?", (song_id,))
            if work.strip():
                self._insert_works_unlocked(song_id, [work.strip()], "manual")
            self._conn.execute(
                """
                UPDATE songs
                SET catalog_lookup = 'matched', catalog_lookup_attempts = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (song_id,),
            )
            return True

    def get_catalog_form(self, file_path: str) -> dict[str, str] | None:
        """The songbook fields for the edit form, names joined for one text box."""
        with self._lock:
            row = self._song_row_unlocked(file_path)
            if row is None:
                return None
            song_id = row["id"]
            credits = self._conn.execute(
                "SELECT role, name FROM song_credits WHERE song_id = ? ORDER BY name",
                (song_id,),
            ).fetchall()
            works = self._conn.execute(
                "SELECT name FROM song_works WHERE song_id = ? ORDER BY name",
                (song_id,),
            ).fetchall()
        grouped: dict[str, list[str]] = {"performer": [], "lyricist": [], "composer": []}
        for credit in credits:
            grouped.setdefault(credit["role"], []).append(credit["name"])
        return {
            "title": row["catalog_title"] or "",
            "performers": ", ".join(grouped["performer"]),
            "lyricists": ", ".join(grouped["lyricist"]),
            "composers": ", ".join(grouped["composer"]),
            "work": ", ".join(item["name"] for item in works),
        }

    def list_credits(self, role: str) -> list[dict]:
        """People who hold `role`, one row per person, with a song count."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT MIN(name) AS name, name_key, MIN(initial) AS initial,
                       COUNT(DISTINCT song_id) AS count
                FROM song_credits
                WHERE role = ?
                GROUP BY name_key
                ORDER BY name
                """,
                (role,),
            ).fetchall()
        return [
            {"name": row["name"], "initial": row["initial"], "count": row["count"]} for row in rows
        ]

    def paths_for_credit(self, role: str, name: str) -> list[str]:
        """Files credited to `name` in `role`. Traditional and simplified match."""
        key = text_key(name)
        pinyin = pinyin_key(name)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT s.file_path
                FROM song_credits c
                JOIN songs s ON s.id = c.song_id
                WHERE c.role = ? AND (c.name_key = ? OR c.name_pinyin = ?)
                """,
                (role, key, pinyin),
            ).fetchall()
        return [row[0] for row in rows]

    def paths_by_title_initial(self, initial: str) -> list[str]:
        """Files whose songbook title starts with this alpha-bar letter."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT file_path FROM songs WHERE title_initial = ?",
                (initial,),
            ).fetchall()
        return [row[0] for row in rows]

    def title_initials(self) -> set[str]:
        """Alpha-bar letters that have at least one songbook title."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT title_initial FROM songs WHERE title_initial IS NOT NULL"
            ).fetchall()
        return {row[0] for row in rows}

    def catalog_blurbs(self, file_paths: list[str]) -> dict[str, str]:
        """One short line per song: original artists and the songbook title."""
        if not file_paths:
            return {}
        placeholders = ",".join("?" * len(file_paths))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT s.file_path, s.catalog_title, c.name
                FROM songs s
                LEFT JOIN song_credits c ON c.song_id = s.id AND c.role = 'performer'
                WHERE s.file_path IN ({placeholders})
                ORDER BY c.name
                """,
                tuple(file_paths),
            ).fetchall()
        grouped: dict[str, dict] = {}
        for row in rows:
            item = grouped.setdefault(
                row["file_path"], {"title": row["catalog_title"], "names": []}
            )
            if row["name"]:
                item["names"].append(row["name"])
        blurbs = {}
        for path, item in grouped.items():
            bits = []
            if item["names"]:
                bits.append("、".join(item["names"]))
            if item["title"]:
                bits.append(item["title"])
            if bits:
                blurbs[path] = " · ".join(bits)
        return blurbs

    def catalog_search_rows(self) -> list[tuple[str, str, str]]:
        """(path, written key, pinyin key) for every song that has a draft."""
        with self._lock:
            songs = self._conn.execute("""
                SELECT id, file_path, catalog_title_key, catalog_title_pinyin
                FROM songs
                WHERE title_source IS NOT NULL
                """).fetchall()
            credits = self._conn.execute(
                "SELECT song_id, name_key, name_pinyin FROM song_credits"
            ).fetchall()
            works = self._conn.execute(
                "SELECT song_id, name_key, name_pinyin FROM song_works"
            ).fetchall()
        by_song: dict[int, list[tuple[str, str]]] = {}
        for row in list(credits) + list(works):
            by_song.setdefault(row["song_id"], []).append((row["name_key"], row["name_pinyin"]))
        result = []
        for song in songs:
            parts = by_song.get(song["id"], [])
            written = " ".join(
                bit for bit in [song["catalog_title_key"] or "", *(key for key, _ in parts)] if bit
            )
            pinyin = " ".join(
                bit
                for bit in [song["catalog_title_pinyin"] or "", *(key for _, key in parts)]
                if bit
            )
            result.append((song["file_path"], written, pinyin))
        return result

    def _ensure_drafts_unlocked(self, file_paths: list[str]) -> None:
        """Write a filename draft where title_source is still NULL.

        Caller holds `self._lock` and is inside a transaction.
        """
        for file_path in file_paths:
            row = self._song_row_unlocked(file_path)
            if row is None or row["title_source"]:
                continue
            title, performers = draft_from_filename(file_path)
            self._set_title_unlocked(row["id"], title, "filename")
            self._insert_credits_unlocked(row["id"], "performer", performers, "filename")
            self._conn.execute(
                """
                UPDATE songs
                SET catalog_lookup = 'pending', updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (row["id"],),
            )

    def _song_row_unlocked(self, file_path: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM songs WHERE file_path = ?", (file_path,)
        ).fetchone()

    def _set_title_unlocked(self, song_id: int, title: str, source: str) -> None:
        cleaned = title.strip()
        self._conn.execute(
            """
            UPDATE songs
            SET catalog_title = ?, catalog_title_key = ?, catalog_title_pinyin = ?,
                title_initial = ?, title_source = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                cleaned,
                text_key(cleaned),
                pinyin_key(cleaned),
                title_initial(cleaned) if cleaned else "numeric",
                source,
                song_id,
            ),
        )

    def _replace_role_unlocked(
        self, song_id: int, role: str, names: list[str], source: str
    ) -> None:
        if not names:
            return
        manual = self._conn.execute(
            """
            SELECT 1 FROM song_credits
            WHERE song_id = ? AND role = ? AND source = 'manual'
            """,
            (song_id, role),
        ).fetchone()
        if manual is not None:
            return
        self._conn.execute(
            "DELETE FROM song_credits WHERE song_id = ? AND role = ?",
            (song_id, role),
        )
        self._insert_credits_unlocked(song_id, role, names, source)

    def _replace_works_unlocked(self, song_id: int, names: list[str], source: str) -> None:
        if not names:
            return
        manual = self._conn.execute(
            "SELECT 1 FROM song_works WHERE song_id = ? AND source = 'manual'",
            (song_id,),
        ).fetchone()
        if manual is not None:
            return
        self._conn.execute("DELETE FROM song_works WHERE song_id = ?", (song_id,))
        self._insert_works_unlocked(song_id, names, source)

    def _insert_credits_unlocked(
        self, song_id: int, role: str, names: list[str], source: str
    ) -> None:
        for name in _unique_names(names):
            self._conn.execute(
                """
                INSERT OR REPLACE INTO song_credits
                    (song_id, role, name, name_key, name_pinyin, initial, source)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    song_id,
                    role,
                    name,
                    text_key(name),
                    pinyin_key(name),
                    title_initial(name),
                    source,
                ),
            )

    def _insert_works_unlocked(self, song_id: int, names: list[str], source: str) -> None:
        for name in _unique_names(names):
            self._conn.execute(
                """
                INSERT OR REPLACE INTO song_works
                    (song_id, name, name_key, name_pinyin, initial, source)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (song_id, name, text_key(name), pinyin_key(name), title_initial(name), source),
            )

    # ------------------------------------------------------------------
    # Metadata (app-level key-value store)
    # ------------------------------------------------------------------

    def get_metadata(self, key: str) -> str | None:
        """Return the value for a metadata key, or None if not set."""
        with self._lock:
            row = self._conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
            return row[0] if row else None

    def set_metadata(self, key: str, value: str) -> None:
        """Set a metadata key-value pair (upsert)."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                (key, value),
            )

    # ------------------------------------------------------------------
    # Generic access (used by PlayHistoryManager for its own tables)
    # ------------------------------------------------------------------
    #
    # The single connection is shared by every thread and is only safe under
    # self._lock, so managers owning tables outside the song library run their
    # SQL through these rather than reaching for self._conn.

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        """Run a read query and return all rows."""
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        """Run a write statement in a transaction and return its cursor."""
        with self._lock, self._conn:
            return self._conn.execute(sql, params)

    # ------------------------------------------------------------------
    # Maintenance
    # ------------------------------------------------------------------

    def check_integrity(self) -> tuple[bool, str]:
        """Run PRAGMA integrity_check. Returns (ok, message)."""
        with self._lock:
            result = self._conn.execute("PRAGMA integrity_check").fetchone()[0]
            return result == "ok", result

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._conn.close()
