"""Separate one song at a time, off the playback thread.

Torch holds the GPU for minutes. The worker is a real OS thread so that wait
does not freeze the web server, which gevent would otherwise share with it.
"""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import tempfile
import threading
from collections.abc import Callable

from pikaraoke.lib.get_platform import get_data_directory
from pikaraoke.lib.vocal_stems import KARAOKE_MODEL_FILENAME, StemStore, pick_accompaniment

Separate = Callable[[str, StemStore], bool]


def _os_thread(target: Callable[[], None], name: str) -> threading.Thread:
    """A thread gevent has not replaced with a greenlet."""
    try:
        from gevent.monkey import get_original

        thread_cls = get_original("threading", "Thread")
    except ImportError:
        thread_cls = threading.Thread
    return thread_cls(target=target, name=name, daemon=True)


def separate_song(file_path: str, store: StemStore) -> bool:
    """Run the karaoke model and cache its accompaniment stem.

    Returns False when the package is missing or the model returns nothing
    usable. The caller plays the original audio in that case.
    """
    try:
        from audio_separator.separator import Separator
    except ImportError:
        logging.error("audio-separator is not installed; lead vocal stays in the mix")
        return False

    model_dir = os.path.join(get_data_directory(), "models")
    os.makedirs(model_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pikaraoke-vocal-") as work:
        source_audio = os.path.join(work, "source.wav")
        if not _extract_audio(file_path, source_audio):
            return False
        separator = Separator(
            model_file_dir=model_dir,
            output_dir=work,
            output_format="FLAC",
        )
        model = _karaoke_model_filename(separator)
        logging.info("Separating lead vocal with %s: %s", model, os.path.basename(file_path))
        separator.load_model(model_filename=model)
        outputs = separator.separate(source_audio)
        paths = _absolute_outputs(outputs, work)
        chosen = pick_accompaniment(paths)
        if chosen is None:
            logging.error("No accompaniment stem for %s (outputs: %s)", file_path, outputs)
            return False
        store.commit(file_path, chosen)
    return True


def _extract_audio(file_path: str, dest: str) -> bool:
    """Write a wav the separator can read. It does not open video containers."""
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", file_path, "-vn", "-ac", "2", "-ar", "44100", dest],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        logging.exception("Could not extract audio for lead-vocal removal: %s", file_path)
        return False
    return os.path.isfile(dest)


def _karaoke_model_filename(separator: object) -> str:
    """Prefer the lead-vocal karaoke checkpoint, else the known filename."""
    names = _listed_models(separator)
    for name in names:
        lowered = name.lower()
        if "karaoke_aufr33_viperx" in lowered and lowered.endswith(".ckpt"):
            return name
    for name in names:
        lowered = name.lower()
        if "mel_band_roformer" in lowered and "karaoke" in lowered and lowered.endswith(".ckpt"):
            return name
    return KARAOKE_MODEL_FILENAME


def _listed_models(separator: object) -> list[str]:
    """Filenames from list_supported_model_files, which is grouped by architecture."""
    method = getattr(separator, "list_supported_model_files", None)
    if not callable(method):
        return []
    names: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            filename = node.get("filename")
            if isinstance(filename, str):
                names.append(filename)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(method())
    return names


def _absolute_outputs(outputs: object, work: str) -> list[str]:
    if not isinstance(outputs, list):
        return []
    paths: list[str] = []
    for item in outputs:
        if not isinstance(item, str):
            continue
        paths.append(item if os.path.isabs(item) else os.path.join(work, item))
    return paths


class VocalWorker:
    """Queues vocal-removal jobs and runs them one after another."""

    def __init__(self, stems: StemStore, separate: Separate = separate_song) -> None:
        self._stems = stems
        self._separate = separate
        self._jobs: queue.Queue[str] = queue.Queue()
        self._pending: set[str] = set()
        self._failed: set[str] = set()
        self._current: str | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the daemon thread. A second call does nothing."""
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = _os_thread(self._loop, "vocal-separation")
        self._thread.start()

    def stop(self) -> None:
        """Ask the thread to leave. An in-flight model run is not cancelled."""
        self._stop.set()

    def request(self, file_path: str) -> None:
        """Queue a file unless it is already cached, queued, or running.

        A previous failure is forgotten, so moving the slider tries again.
        """
        with self._lock:
            self._failed.discard(file_path)
            if file_path in self._pending or file_path == self._current:
                return
        if self._stems.ready(file_path):
            return
        with self._lock:
            if file_path in self._pending or file_path == self._current:
                return
            self._pending.add(file_path)
        self._jobs.put(file_path)

    def status(self, file_path: str) -> str:
        """ready, working, failed, or idle."""
        if self._stems.ready(file_path):
            return "ready"
        with self._lock:
            if file_path == self._current or file_path in self._pending:
                return "working"
            if file_path in self._failed:
                return "failed"
        return "idle"

    def run_once(self) -> bool:
        """Separate one queued file. Returns False when the queue is empty."""
        try:
            file_path = self._jobs.get_nowait()
        except queue.Empty:
            return False
        self._run(file_path)
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                file_path = self._jobs.get(timeout=0.5)
            except queue.Empty:
                continue
            self._run(file_path)

    def _run(self, file_path: str) -> None:
        with self._lock:
            self._pending.discard(file_path)
            self._current = file_path
        try:
            if self._stems.ready(file_path):
                return
            ok = self._separate(file_path, self._stems)
            if not ok:
                logging.error("Lead vocal separation failed for %s", file_path)
                with self._lock:
                    self._failed.add(file_path)
        except Exception:
            logging.exception("Lead vocal separation failed for %s", file_path)
            with self._lock:
                self._failed.add(file_path)
        finally:
            with self._lock:
                if self._current == file_path:
                    self._current = None
