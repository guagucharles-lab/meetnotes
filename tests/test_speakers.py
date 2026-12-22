"""Telling the other speakers apart: line assignment, labels for the app,
the transcript Claude sees, and one real run of the voice models on three
synthetic voices (needs espeak-ng and a network the first time)."""
import json
import shutil
import subprocess
import wave

import numpy as np
import pytest

from meetnotes import speakers as sp
from meetnotes.config import Config

TRANSCRIPT = """# Transcript

[00:00:01] Me: Aloitetaan.
[00:00:03] Others: Hei, olen Jari.
[00:00:08] Others: Ja minä olen Mira.
[00:00:12] (recording paused)
[00:00:14] Others: Jari tässä taas.
[00:00:20] Me: Kiitos.
"""
SEGMENTS = [(2.6, 7.5, 0), (8.1, 11.0, 1), (13.8, 18.0, 0)]


def test_lines_go_to_the_voice_that_talks_most():
    assert sp.assign(TRANSCRIPT, SEGMENTS, "Others") == {"00:00:03": 1, "00:00:08": 2, "00:00:14": 1}


def test_labels_and_transcript_for_claude(tmp_path):
    (tmp_path / "speakers.json").write_text(json.dumps({
        "who": "Others", "segments": SEGMENTS, "lines": sp.assign(TRANSCRIPT, SEGMENTS, "Others"), "names": {"1": "Jari Kontio"}}))
    lab = sp.labels(tmp_path)
    assert lab["lines"] == {"00:00:03": "Jari Kontio", "00:00:08": "Puhuja 2", "00:00:14": "Jari Kontio"}
    assert lab["talk"][0] == {"label": "Jari Kontio", "seconds": 9}
    text = sp.labelled_transcript(tmp_path, TRANSCRIPT)
    assert "[00:00:03] Jari Kontio: Hei, olen Jari." in text and "[00:00:08] Speaker 2: Ja minä" in text
    assert "[00:00:01] Me: Aloitetaan." in text and "(recording paused)" in text


def test_no_file_means_no_labels(tmp_path):
    assert sp.labels(tmp_path) == {} and sp.labelled_transcript(tmp_path, TRANSCRIPT) == TRANSCRIPT


def test_corrupt_download_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETNOTES_STATE_DIR", str(tmp_path))
    with pytest.raises(RuntimeError, match="checksum"):
        sp.ensure_models(fetch=lambda url, dest: dest.write_bytes(b"not a model"))
    assert not list(sp.models_dir().glob("*.part"))


VOICES = [("fi+m3", "Hei kaikki, aloitetaan tämän viikon palaveri."),
          ("fi+f2", "Kiitos. Minulla on kolme asiaa tänään, ensimmäinen on budjetti."),
          ("fi+m7", "Budjetista sen verran, että olemme alittaneet sen hieman."),
          ("fi+f2", "Hyvä kuulla. Toinen asia on aikataulu ja toimitukset."),
          ("fi+m3", "Aikataulu pitää, toimitus on perjantaina.")]


@pytest.fixture(scope="session")
def model_cache(tmp_path_factory, request):
    cache = request.config.cache.mkdir("speaker-models")
    import os
    old = os.environ.get("MEETNOTES_STATE_DIR")
    os.environ["MEETNOTES_STATE_DIR"] = str(cache)
    try:
        sp.ensure_models()
    except Exception as exc:  # offline
        pytest.skip(f"voice models not available: {exc}")
    finally:
        if old is None:
            os.environ.pop("MEETNOTES_STATE_DIR", None)
        else:
            os.environ["MEETNOTES_STATE_DIR"] = old
    return cache


def test_real_voices_are_told_apart_and_named(tmp_path, model_cache, monkeypatch):
    pytest.importorskip("sherpa_onnx")
    if not shutil.which("espeak-ng"):
        pytest.skip("espeak-ng not installed")
    monkeypatch.setenv("MEETNOTES_STATE_DIR", str(model_cache))
    parts, lines, t = [], ["# Transcript", ""], 0.0
    for i, (voice, text) in enumerate(VOICES):
        f = tmp_path / f"p{i}.wav"
        subprocess.run(["espeak-ng", "-v", voice, "-s", "150", "-w", str(f), text], check=True)
        with wave.open(str(f)) as w:
            a = np.frombuffer(w.readframes(w.getnframes()), np.int16)
            rate = w.getframerate()
        a = np.interp(np.arange(0, len(a), rate / 16000), np.arange(len(a)), a).astype(np.int16)
        lines.append(f"[00:00:{int(t) + 1:02d}] Others: {text}")
        parts += [a, np.zeros(8000, np.int16)]
        t += (len(a) + 8000) / 16000
    others = np.concatenate(parts)
    folder = tmp_path / "meeting"
    folder.mkdir()
    with wave.open(str(folder / "audio.wav"), "wb") as w:   # left: me (silent), right: the others
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(np.column_stack([np.zeros_like(others), others]).tobytes())
    (folder / "transcript.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / "meta.json").write_text(json.dumps({"title": "T", "event": {"attendees": ["Jari Kontio", "Mira Lahti"]}}))
    asked = []

    def namer(text, attendees, model):
        asked.append((text, attendees))
        return {"1": "Jari Kontio"}
    data = sp.identify(folder, Config(), namer=namer)
    order = [data["lines"][ln[1:9]] for ln in lines[2:]]
    assert order[0] == order[4] and order[1] == order[3]        # same voice, same speaker
    assert len({order[0], order[1], order[2]}) == 3             # three different voices
    assert "Speaker 1:" in asked[0][0] and asked[0][1] == ["Jari Kontio", "Mira Lahti"]
    assert sp.labels(folder)["lines"][lines[2][1:9]] == "Jari Kontio"
