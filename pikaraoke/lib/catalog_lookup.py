"""Fill lyricist, composer and show for one song already in the library.

Wikidata first, MusicBrainz if that has no matching title. A result whose title
does not match the filename draft is dropped, so a popular homonym is not
written onto the wrong song.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

import requests

from pikaraoke.lib.song_catalog import people_overlap, titles_match

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
MUSICBRAINZ_API = "https://musicbrainz.org/ws/2"
_USER_AGENT = "PiKaraoke/1.23.0 (https://github.com/vicwomg/pikaraoke)"
_TIMEOUT = 10

HttpGet = Callable[..., requests.Response]


@dataclass
class CatalogHit:
    """Credits a lookup is willing to attach to one local song."""

    title: str
    performers: list[str] = field(default_factory=list)
    lyricists: list[str] = field(default_factory=list)
    composers: list[str] = field(default_factory=list)
    works: list[str] = field(default_factory=list)
    source: str = ""


def lookup_song(
    title: str,
    performers: list[str],
    get: HttpGet | None = None,
) -> CatalogHit | None:
    """Look up one song. Returns None when nothing matches the title."""
    if not title.strip():
        return None
    http_get = get or _http_get
    hit = _wikidata(title, performers, http_get)
    if hit is not None:
        return hit
    return _musicbrainz(title, performers, http_get)


def _http_get(url: str, **kwargs) -> requests.Response:
    headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
    headers.update(kwargs.pop("headers", {}))
    response = requests.get(url, headers=headers, timeout=_TIMEOUT, **kwargs)
    response.raise_for_status()
    return response


def _wikidata(title: str, performers: list[str], get: HttpGet) -> CatalogHit | None:
    found = get(
        WIKIDATA_API,
        params={
            "action": "wbsearchentities",
            "search": title,
            "language": "zh",
            "uselang": "zh",
            "type": "item",
            "format": "json",
            "limit": 5,
        },
    ).json()
    ids = [item["id"] for item in found.get("search", []) if item.get("id")]
    if not ids:
        return None
    entities = _wikidata_entities(ids, get)
    for entity_id in ids:
        entity = entities.get(entity_id) or {}
        label = _entity_label(entity)
        if not titles_match(title, label):
            continue
        performer_ids = _claim_ids(entity, "P175")
        composer_ids = _claim_ids(entity, "P86")
        lyricist_ids = _claim_ids(entity, "P676")
        work_ids = _claim_ids(entity, "P179") or _claim_ids(entity, "P361")
        names = _wikidata_labels(
            performer_ids + composer_ids + lyricist_ids + work_ids,
            entities,
            get,
        )
        found_performers = [names[item] for item in performer_ids if item in names]
        if performers and found_performers and not people_overlap(performers, found_performers):
            continue
        return CatalogHit(
            title=label or title,
            performers=found_performers,
            lyricists=[names[item] for item in lyricist_ids if item in names],
            composers=[names[item] for item in composer_ids if item in names],
            works=[names[item] for item in work_ids if item in names],
            source="wikidata",
        )
    return None


def _wikidata_entities(ids: list[str], get: HttpGet) -> dict:
    if not ids:
        return {}
    payload = get(
        WIKIDATA_API,
        params={
            "action": "wbgetentities",
            "ids": "|".join(ids),
            "props": "labels|claims",
            "languages": "zh|zh-hans|zh-hant|en",
            "format": "json",
        },
    ).json()
    return payload.get("entities") or {}


def _wikidata_labels(ids: list[str], known: dict, get: HttpGet) -> dict[str, str]:
    missing = [entity_id for entity_id in dict.fromkeys(ids) if entity_id not in known]
    entities = dict(known)
    if missing:
        entities.update(_wikidata_entities(missing, get))
    labels = {}
    for entity_id in ids:
        label = _entity_label(entities.get(entity_id) or {})
        if label:
            labels[entity_id] = label
    return labels


def _entity_label(entity: dict) -> str:
    labels = entity.get("labels") or {}
    for language in ("zh", "zh-hans", "zh-hant", "en"):
        label = (labels.get(language) or {}).get("value")
        if label:
            return label
    return ""


def _claim_ids(entity: dict, prop: str) -> list[str]:
    found = []
    for claim in (entity.get("claims") or {}).get(prop) or []:
        snak = claim.get("mainsnak") or {}
        if snak.get("snaktype") != "value":
            continue
        value = (snak.get("datavalue") or {}).get("value")
        if isinstance(value, dict) and value.get("id"):
            found.append(value["id"])
    return found


def _musicbrainz(title: str, performers: list[str], get: HttpGet) -> CatalogHit | None:
    query = f'recording:"{title}"'
    if performers:
        query += f' AND artist:"{performers[0]}"'
    try:
        payload = get(
            f"{MUSICBRAINZ_API}/recording/",
            params={"query": query, "fmt": "json", "limit": 5},
        ).json()
    except requests.RequestException:
        logging.warning("MusicBrainz search failed for %s", title)
        return None
    for recording in payload.get("recordings") or []:
        rec_title = recording.get("title") or ""
        if not titles_match(title, rec_title):
            continue
        artists = [
            item["name"]
            for item in recording.get("artist-credit") or []
            if isinstance(item, dict) and item.get("name")
        ]
        if performers and artists and not people_overlap(performers, artists):
            continue
        lyricists, composers, works = _musicbrainz_work(recording.get("id"), get)
        return CatalogHit(
            title=rec_title or title,
            performers=artists,
            lyricists=lyricists,
            composers=composers,
            works=works,
            source="musicbrainz",
        )
    return None


def _musicbrainz_work(
    recording_id: str | None, get: HttpGet
) -> tuple[list[str], list[str], list[str]]:
    if not recording_id:
        return [], [], []
    try:
        recording = get(
            f"{MUSICBRAINZ_API}/recording/{recording_id}",
            params={"inc": "work-rels", "fmt": "json"},
        ).json()
    except requests.RequestException:
        logging.warning("MusicBrainz recording lookup failed for %s", recording_id)
        return [], [], []
    for relation in recording.get("relations") or []:
        if relation.get("target-type") != "work":
            continue
        work = relation.get("work") or {}
        work_id = work.get("id")
        if not work_id:
            continue
        return _musicbrainz_work_credits(work_id, get)
    return [], [], []


def _musicbrainz_work_credits(work_id: str, get: HttpGet) -> tuple[list[str], list[str], list[str]]:
    try:
        work = get(
            f"{MUSICBRAINZ_API}/work/{work_id}",
            params={"inc": "artist-rels", "fmt": "json"},
        ).json()
    except requests.RequestException:
        logging.warning("MusicBrainz work lookup failed for %s", work_id)
        return [], [], []
    lyricists = []
    composers = []
    for relation in work.get("relations") or []:
        artist = (relation.get("artist") or {}).get("name")
        if not artist:
            continue
        if relation.get("type") == "lyricist":
            lyricists.append(artist)
        elif relation.get("type") == "composer":
            composers.append(artist)
    works = []
    work_title = work.get("title") or ""
    # A work titled the same as the song is the song, not a show or an album.
    if work.get("type") in {"Soundtrack", "Mass"} and work_title:
        works.append(work_title)
    return lyricists, composers, works
