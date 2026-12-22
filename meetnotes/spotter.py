"""Hears the safe word within a couple of seconds.

The meeting itself is transcribed in ~30 s chunks, so on its own the safe
word would act half a minute late. The spotter listens to your microphone
only: every two seconds, if you have been speaking (and louder than the
speakers, so it isn't the others' voices leaking into the mic), it runs a
small Whisper model on the last four seconds. When it hears the word, the
session keeps what came before it and stops listening.
"""
from __future__ import annotations

import collections
import logging
import threading

import numpy as np

from .audio import TARGET_RATE
from .safeword import contains_safe_word

log = logging.getLogger("meetnotes")

WINDOW_S = 4.0
EVERY_S = 2.0
MIN_LEVEL = 250.0      # mean |sample| of your mic while you speak (int16)


class RecentAudio:
    """The last few seconds of mic/system audio, with the meeting time they end at."""

    def __init__(self, seconds: float = 8.0) -> None:
        self.max = int(seconds * TARGET_RATE)
        self._mic: collections.deque = collections.deque()
        self._sys: collections.deque = collections.deque()
        self._len = 0
        self.end_t = 0.0
        self._lock = threading.Lock()

    def add(self, mic: np.ndarray, system: np.ndarray, end_t: float) -> None:
        with self._lock:
            self._mic.append(mic)
            self._sys.append(system)
            self._len += len(mic)
            self.end_t = end_t
            while self._len - len(self._mic[0]) >= self.max:
                self._len -= len(self._mic.popleft())
                self._sys.popleft()

    def clear(self) -> None:
        with self._lock:
            self._mic.clear(), self._sys.clear()
            self._len = 0

    def last(self, seconds: float) -> tuple[np.ndarray, np.ndarray, float]:
        """(mic, system, start time) of the last `seconds`."""
        with self._lock:
            if not self._len:
                return np.zeros(0, np.int16), np.zeros(0, np.int16), self.end_t
            mic = np.concatenate(self._mic)
            sys_ = np.concatenate(self._sys)
            end = self.end_t
        n = min(len(mic), int(seconds * TARGET_RATE))
        return mic[-n:], sys_[-n:], end - n / TARGET_RATE


class SafeWordSpotter:
    def __init__(self, word: str, transcriber, recent: RecentAudio, on_hit) -> None:
        self.word = word
        self.transcriber = transcriber
        self.recent = recent
        self.on_hit = on_hit          # called with the meeting time the word was said
        self._last_end = -1.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.checks = 0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="safe-word")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stop.wait(EVERY_S):
            try:
                if self.check():
                    return
            except Exception as exc:  # the main transcription still catches the word
                log.warning("safe word spotter: %s", exc)
                if self._stop.wait(10):
                    return

    def check(self) -> bool:
        """Look at the newest audio once. True when the word was heard."""
        mic, system, start = self.recent.last(WINDOW_S)
        end = start + len(mic) / TARGET_RATE
        if len(mic) < TARGET_RATE or end <= self._last_end:
            return False
        self._last_end = end
        level = float(np.abs(mic.astype(np.float32)).mean())
        if level < MIN_LEVEL:
            return False
        if len(system) and float(np.abs(system.astype(np.float32)).mean()) > level:
            return False  # the speakers are louder: the others are talking
        self.checks += 1
        for seg in self.transcriber.transcribe(mic, start, "Me"):
            if seg.no_speech <= 0.6 and contains_safe_word(seg.text, self.word):
                log.info("Safe word heard by the spotter at %.1f s.", seg.start)
                self.on_hit(max(0.0, seg.start))
                return True
        return False


def make_spotter_transcriber(cfg):
    """A small, fast model in its own worker process, biased towards the word."""
    import os
    if os.environ.get("MEETNOTES_E2E_SPOTTER"):  # end-to-end tests only
        from ._testing import ScriptSpotter
        return ScriptSpotter(os.environ["MEETNOTES_E2E_SPOTTER"])
    from .whisperproc import IsolatedTranscriber, state
    model = "small" if state().get("device") == "cuda" else "base"
    return IsolatedTranscriber(model, cfg.whisper_device, cfg.whisper_compute_type, cfg.language, [cfg.safe_word])
