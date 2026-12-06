"""Cache keys and accompaniment picking, without running a model."""

import json
import os

from pikaraoke.lib.vocal_stems import StemStore, pick_accompaniment, stem_key


def test_youtube_id_is_the_cache_key():
    assert stem_key("/songs/萍聚---8JsQQ0AlX6M.mp4") == "8JsQQ0AlX6M"


def test_pick_accompaniment_skips_the_vocal_stem(tmp_path):
    vocal = tmp_path / "song_(Vocals)_model.flac"
    instrumental = tmp_path / "song_(Instrumental)_model.flac"
    vocal.write_bytes(b"v")
    instrumental.write_bytes(b"i")
    assert pick_accompaniment([str(vocal), str(instrumental)]) == str(instrumental)


def test_pick_accompaniment_refuses_a_vocal_only_result(tmp_path):
    vocal = tmp_path / "song_(Vocals)_model.flac"
    vocal.write_bytes(b"v")
    assert pick_accompaniment([str(vocal)]) is None


def test_ready_stem_matches_the_source_file(tmp_path):
    source = tmp_path / "song---aaaaaaaaaaa.mp4"
    source.write_bytes(b"audio")
    store = StemStore(str(tmp_path / "stems"))
    produced = tmp_path / "out.flac"
    produced.write_bytes(b"stem")
    assert store.ready(str(source)) is False
    store.commit(str(source), str(produced))
    assert store.ready_path(str(source)) == store.accompaniment_path(str(source))
    source.write_bytes(b"audio-changed")
    assert store.ready(str(source)) is False


def test_commit_records_size_and_mtime(tmp_path):
    source = tmp_path / "song.mp4"
    source.write_bytes(b"audio")
    store = StemStore(str(tmp_path / "stems"))
    produced = tmp_path / "out.flac"
    produced.write_bytes(b"stem")
    store.commit(str(source), str(produced))
    meta = json.loads(
        (tmp_path / "stems" / (stem_key(str(source)) + ".json")).read_text(encoding="utf-8")
    )
    stat = os.stat(source)
    assert meta == {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
