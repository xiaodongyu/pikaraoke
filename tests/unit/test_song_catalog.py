"""Songbook drafts, search, and lookup results."""

import os

from pikaraoke.lib.catalog_lookup import CatalogHit, lookup_song
from pikaraoke.lib.catalog_worker import CatalogWorker
from pikaraoke.lib.events import EventSystem
from pikaraoke.lib.karaoke_database import KaraokeDatabase
from pikaraoke.lib.library_scanner import build_song_record
from pikaraoke.lib.song_catalog import draft_from_filename, pinyin_key
from pikaraoke.lib.song_manager import SongManager


def _touch(path: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb"):
        pass
    return path


def test_filename_draft_splits_chinese_karaoke_names():
    title, artists = draft_from_filename(
        "/songs/(伴奏版)李翊君+李富興-萍聚(DIY卡拉OK字幕)---8JsQQ0AlX6M.mp4"
    )
    assert title == "萍聚"
    assert artists == ["李翊君", "李富興"]


def test_filename_draft_keeps_a_hyphenated_band_name():
    title, artists = draft_from_filename("/songs/AC-DC - Highway to Hell---xxxxxxxxxxx.mp4")
    assert artists == ["AC-DC"]
    assert title == "Highway to Hell"


def test_filename_without_an_artist_is_just_a_title():
    title, artists = draft_from_filename("/songs/Never Gonna Give You Up.mp4")
    assert title == "Never Gonna Give You Up"
    assert artists == []


def test_traditional_and_simplified_names_share_a_pinyin_key():
    assert pinyin_key("李富兴") == pinyin_key("李富興")


def test_inserting_a_song_writes_a_searchable_draft(tmp_path):
    library = tmp_path / "songs"
    filename = "(伴奏版)李翊君+李富興-萍聚(DIY卡拉OK字幕)---8JsQQ0AlX6M.mp4"
    path = _touch(str(library / filename))
    db = KaraokeDatabase(str(tmp_path / "pikaraoke.db"))
    db.insert_songs([build_song_record(path)])

    form = db.get_catalog_form(path)
    assert form["title"] == "萍聚"
    assert "李翊君" in form["performers"]
    assert "李富興" in form["performers"]

    manager = SongManager(str(library), db=db, events=EventSystem())
    manager.songs.add(path)
    # The simplified spelling is not in the filename.
    assert manager.search("李富兴") == [path]
    assert manager.search("萍聚") == [path]
    db.close()


def test_a_hand_edit_is_not_replaced_by_a_later_lookup(tmp_path):
    path = _touch(str(tmp_path / "songs" / "萍聚---8JsQQ0AlX6M.mp4"))
    db = KaraokeDatabase(str(tmp_path / "pikaraoke.db"))
    db.insert_songs([build_song_record(path)])
    assert db.save_catalog_manual(path, "萍聚", ["李翊君"], ["庄奴"], ["古月"], "电视剧")

    hit = CatalogHit(
        title="别的歌",
        performers=["别人"],
        lyricists=["别的词"],
        composers=["别的曲"],
        works=["别的剧"],
        source="wikidata",
    )
    db.apply_catalog_hit(path, hit)
    form = db.get_catalog_form(path)
    db.close()
    assert form["title"] == "萍聚"
    assert form["performers"] == "李翊君"
    assert form["lyricists"] == "庄奴"
    assert form["composers"] == "古月"
    assert form["work"] == "电视剧"


def test_lookup_keeps_a_matching_title_and_drops_a_homonym():
    payload = {
        "search": [{"id": "Q1"}, {"id": "Q2"}],
        "entities": {
            "Q1": {
                "labels": {"zh": {"value": "萍聚"}},
                "claims": {
                    "P175": [_entity_claim("Q10")],
                    "P676": [_entity_claim("Q11")],
                    "P86": [_entity_claim("Q12")],
                },
            },
            "Q2": {"labels": {"zh": {"value": "完全另一首歌"}}, "claims": {}},
            "Q10": {"labels": {"zh": {"value": "李翊君"}}},
            "Q11": {"labels": {"zh": {"value": "庄奴"}}},
            "Q12": {"labels": {"zh": {"value": "古月"}}},
        },
    }

    def get(url, **kwargs):
        class Response:
            def json(self):
                params = kwargs.get("params") or {}
                if params.get("action") == "wbsearchentities":
                    return {"search": payload["search"]}
                ids = (params.get("ids") or "").split("|")
                return {"entities": {item: payload["entities"][item] for item in ids}}

            def raise_for_status(self):
                return None

        return Response()

    hit = lookup_song("萍聚", ["李翊君"], get=get)
    assert hit is not None
    assert hit.title == "萍聚"
    assert hit.performers == ["李翊君"]
    assert hit.lyricists == ["庄奴"]
    assert hit.composers == ["古月"]
    assert hit.source == "wikidata"


def test_worker_writes_a_hit_and_stops_retrying(tmp_path):
    path = _touch(str(tmp_path / "songs" / "萍聚---8JsQQ0AlX6M.mp4"))
    db = KaraokeDatabase(str(tmp_path / "pikaraoke.db"))
    db.insert_songs([build_song_record(path)])
    hit = CatalogHit(title="萍聚", lyricists=["庄奴"], composers=["古月"], source="wikidata")
    worker = CatalogWorker(db, lookup=lambda title, performers: hit)
    assert worker.run_once() is True
    form = db.get_catalog_form(path)
    assert form["lyricists"] == "庄奴"
    assert db.next_catalog_lookup() is None
    db.close()


def _entity_claim(entity_id: str) -> dict:
    return {"mainsnak": {"snaktype": "value", "datavalue": {"value": {"id": entity_id}}}}
