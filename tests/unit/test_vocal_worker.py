"""The vocal worker runs one song at a time and does not repeat a finished stem."""

from pikaraoke.lib.vocal_stems import StemStore
from pikaraoke.lib.vocal_worker import VocalWorker


def _source(tmp_path, name="song---bbbbbbbbbbb.mp4"):
    path = tmp_path / name
    path.write_bytes(b"song")
    return str(path)


def test_a_cached_song_is_not_separated_again(tmp_path):
    store = StemStore(str(tmp_path / "stems"))
    source = _source(tmp_path)
    produced = tmp_path / "made.flac"
    produced.write_bytes(b"stem")
    store.commit(source, str(produced))
    calls = []

    def separate(path, stems):
        calls.append(path)
        return True

    worker = VocalWorker(store, separate)
    worker.request(source)
    assert worker.run_once() is False
    assert calls == []
    assert worker.status(source) == "ready"


def test_failure_plays_as_failed_until_asked_again(tmp_path):
    store = StemStore(str(tmp_path / "stems"))
    source = _source(tmp_path)
    calls = []

    def separate(path, stems):
        calls.append(path)
        return False

    worker = VocalWorker(store, separate)
    worker.request(source)
    assert worker.run_once() is True
    assert worker.status(source) == "failed"
    assert worker.run_once() is False
    worker.request(source)
    assert worker.run_once() is True
    assert calls == [source, source]


def test_one_success_caches_and_is_not_rerun(tmp_path):
    store = StemStore(str(tmp_path / "stems"))
    source = _source(tmp_path)
    produced = tmp_path / "made.flac"
    produced.write_bytes(b"stem")

    def separate(path, stems):
        stems.commit(path, str(produced))
        return True

    worker = VocalWorker(store, separate)
    worker.request(source)
    worker.request(source)
    assert worker.run_once() is True
    assert worker.run_once() is False
    assert store.ready(source) is True


def test_full_vocal_level_does_not_queue_separation(tmp_path):
    from pikaraoke.karaoke import Karaoke
    from pikaraoke.lib.karaoke_database import KaraokeDatabase

    db = KaraokeDatabase(str(tmp_path / "pikaraoke.db"))
    path = "/songs/Song---ccccccccccc.mp4"
    db.insert_songs([{"file_path": path, "youtube_id": "ccccccccccc", "format": "mp4"}])

    class Worker:
        def __init__(self):
            self.paths = []

        def request(self, file_path):
            self.paths.append(file_path)

    host = type("Host", (), {})()
    host.db = db
    host.vocal_worker = Worker()
    host.update_now_playing_socket = lambda: None
    assert Karaoke.set_vocal_level(host, path, 100) is True
    assert host.vocal_worker.paths == []
    assert Karaoke.set_vocal_level(host, path, 30) is True
    assert host.vocal_worker.paths == [path]
    db.close()


def test_request_vocals_does_not_block_playback(tmp_path):
    from pikaraoke.karaoke import Karaoke
    from pikaraoke.lib.karaoke_database import KaraokeDatabase
    from pikaraoke.lib.vocal_stems import StemStore

    db = KaraokeDatabase(str(tmp_path / "pikaraoke.db"))
    path = "/songs/Song---ddddddddddd.mp4"
    db.insert_songs([{"file_path": path, "youtube_id": "ddddddddddd", "format": "mp4"}])
    db.set_vocal_level(path, 40)

    class Worker:
        def __init__(self):
            self.paths = []

        def request(self, file_path):
            self.paths.append(file_path)

        def status(self, file_path):
            return "working"

    host = type("Host", (), {})()
    host.db = db
    host.vocal_stems = StemStore(str(tmp_path / "stems"))
    host.vocal_worker = Worker()
    Karaoke._request_vocals_if_needed(host, path)
    assert host.vocal_worker.paths == [path]
    assert Karaoke._vocal_separating(host, path) is True
    db.close()
