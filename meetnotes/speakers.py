"""Who said what: telling the other participants apart by voice.

During a call your own voice comes from the microphone and everyone else's
from the speakers, so the transcript knows "me" from "others". This module
splits "others" into Speaker 1, 2, 3... by voice (speaker diarization), runs
locally after the meeting and never sends audio anywhere. Claude then reads
the transcript and the calendar's attendees and puts names on the speakers
where the conversation makes it clear ("Thanks, Jari"); the rest stay numbered.

The voice models (pyannote segmentation 3.0 and 3D-Speaker ERes2Net, ~46 MB,
via sherpa-onnx) are downloaded on first use and checked against fixed
checksums. Like Whisper, they run in a separate process so a crash in native
code can't take the app down.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np

log = logging.getLogger("meetnotes")

RATE = 16000
THRESHOLD = 0.5      # clustering distance: lower = more speakers
REL = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
MODELS = {
    "segmentation": {"url": f"{REL}/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2",
                     "sha256": "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488",
                     "file": "sherpa-onnx-pyannote-segmentation-3-0/model.int8.onnx"},
    "embedding": {"url": f"{REL}/speaker-recongition-models/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
                  "sha256": "f1ee61be04000b50392a63442e5dd9feaea7e81dddd494d3647cf1c3d88a1498",
                  "file": "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"},
}
_LINE_RE = re.compile(r"^\[(\d\d):(\d\d):(\d\d)\]\s*(?:(Me|Others):)?\s*(.*)$")
_RUN_LOCK = threading.Lock()


def models_dir() -> Path:
    from .config import state_dir
    d = state_dir() / "models" / "speakers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def ensure_models(fetch=None) -> dict[str, Path]:
    """Download the two voice models once; refuse anything with the wrong checksum."""
    import hashlib
    import shutil
    d = models_dir()
    out = {}
    for key, m in MODELS.items():
        target = d / m["file"]
        if not target.exists():
            name = m["url"].rsplit("/", 1)[-1]
            tmp = d / (name + ".part")
            log.info("Downloading the %s voice model (first time only)...", key)
            if fetch:
                fetch(m["url"], tmp)
            else:
                req = urllib.request.Request(m["url"], headers={"User-Agent": "meetnotes"})
                with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as fh:
                    shutil.copyfileobj(r, fh)
            h = hashlib.sha256(tmp.read_bytes()).hexdigest()
            if h != m["sha256"]:
                tmp.unlink(missing_ok=True)
                raise RuntimeError(f"the {key} model download is corrupt (checksum mismatch)")
            if name.endswith(".tar.bz2"):
                with tarfile.open(tmp, "r:bz2") as tar:
                    member = tar.getmember(m["file"])
                    member.name = m["file"]  # only this one file, at a fixed path
                    tar.extract(member, d, filter="data") if hasattr(tarfile, "data_filter") else tar.extract(member, d)
                tmp.unlink()
            else:
                tmp.replace(target)
        out[key] = target
    return out


# -- the worker side (separate process) -------------------------------------

def diarize_samples(samples: np.ndarray, models: dict[str, Path], threads: int = 2,
                    num_speakers: int = -1) -> list[tuple[float, float, int]]:
    import sherpa_onnx as so
    cfg = so.OfflineSpeakerDiarizationConfig(
        segmentation=so.OfflineSpeakerSegmentationModelConfig(
            pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(models["segmentation"])),
            num_threads=threads),
        embedding=so.SpeakerEmbeddingExtractorConfig(model=str(models["embedding"]), num_threads=threads),
        clustering=so.FastClusteringConfig(num_clusters=num_speakers, threshold=THRESHOLD),
        min_duration_on=0.3, min_duration_off=0.5)
    d = so.OfflineSpeakerDiarization(cfg)
    audio = samples.astype(np.float32) / 32768.0
    return [(round(s.start, 2), round(s.end, 2), int(s.speaker)) for s in d.process(audio).sort_by_start_time()]


def _main(argv: list[str]) -> int:
    wav, channel, out, threads = argv[1], argv[2], argv[3], int(argv[4])
    from .audio import read_wav_channels
    left, right, rate = read_wav_channels(Path(wav))
    samples = right if channel == "system" else left
    if rate != RATE:
        raise SystemExit(f"expected {RATE} Hz audio, got {rate}")
    models = {k: models_dir() / m["file"] for k, m in MODELS.items()}
    segs = diarize_samples(samples, models, threads)
    Path(out).write_text(json.dumps(segs))
    return 0


# -- the app side ----------------------------------------------------------------

def _parse(transcript: str) -> list[tuple[int, str, str, str]]:
    """[(seconds, "HH:MM:SS", speaker, text)] for spoken lines."""
    rows = []
    for line in transcript.splitlines():
        m = _LINE_RE.match(line)
        if m and m.group(5).strip() and not re.fullmatch(r"\(.*\)", m.group(5).strip()):
            secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
            rows.append((secs, f"{m.group(1)}:{m.group(2)}:{m.group(3)}", m.group(4) or "", m.group(5).strip()))
    return rows


def assign(transcript: str, segments: list, who: str) -> dict[str, int]:
    """Speaker number (from 1) for each transcript line said by `who`
    ("Others", or "" for a phone recording), keyed by its timestamp.
    A line lasts until the next one starts (at most 30 s); it goes to the
    voice that talks most in that time."""
    rows = _parse(transcript)
    out: dict[str, int] = {}
    for i, (start, ts, speaker, _text) in enumerate(rows):
        if speaker != who:
            continue
        nxt = next((r[0] for r in rows[i + 1:] if r[0] > start), start + 10)
        end = min(max(nxt, start + 1), start + 30)
        talk: dict[int, float] = {}
        for a, b, k in segments:
            ov = min(end, b) - max(start - 0.5, a)
            if ov > 0:
                talk[k] = talk.get(k, 0.0) + ov
        if not talk:  # nothing overlaps (timestamps are whole seconds): nearest voice within 2 s
            near = min(segments, key=lambda s: min(abs(s[0] - start), abs(s[1] - start)), default=None)
            if near is None or min(abs(near[0] - start), abs(near[1] - start)) > 2:
                continue
            talk = {near[2]: 1.0}
        out[ts] = max(talk, key=talk.get) + 1
    return out


def load(folder: Path) -> dict:
    try:
        return json.loads((folder / "speakers.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def labels(folder: Path) -> dict:
    """For the meeting page: {"lines": {ts: label}, "talk": [{"label", "seconds"}]}.
    Labels are names where known, else "Puhuja N"."""
    data = load(folder)
    if not data.get("lines"):
        return {}
    names = data.get("names") or {}
    name = lambda k: names.get(str(k)) or f"Puhuja {k}"  # noqa: E731
    talk: dict[int, float] = {}
    for a, b, k in data.get("segments", []):
        talk[k + 1] = talk.get(k + 1, 0.0) + (b - a)
    return {"lines": {ts: name(k) for ts, k in data["lines"].items()},
            "talk": [{"label": name(k), "seconds": round(v)} for k, v in sorted(talk.items(), key=lambda kv: -kv[1])],
            "who": data.get("who", "Others")}


def labelled_transcript(folder: Path, transcript: str) -> str:
    """The transcript with "Others:" replaced by each line's speaker, for Claude."""
    data = load(folder)
    lines, who = data.get("lines") or {}, data.get("who", "Others")
    if not lines:
        return transcript
    names = data.get("names") or {}
    out = []
    for line in transcript.splitlines():
        m = _LINE_RE.match(line)
        if m and (m.group(4) or "") == who:
            ts = f"{m.group(1)}:{m.group(2)}:{m.group(3)}"
            if ts in lines:
                k = lines[ts]
                line = f"[{ts}] {names.get(str(k)) or f'Speaker {k}'}: {m.group(5)}"
        out.append(line)
    return "\n".join(out)


NAMES_SYSTEM = """You put names on the voices in a meeting transcript. Lines by
"Me" are the user. The other participants were told apart by voice and are
labelled Speaker 1, Speaker 2, ... For each speaker, give their name only if
the transcript makes it clear: someone addresses them by name right before
they answer, they introduce themselves, or the attendee list leaves exactly
one possibility. Use the attendee list's spelling when it matches. If unsure,
leave the name empty: a wrong name is worse than none."""

NAMES_SCHEMA = {
    "type": "object",
    "properties": {"speakers": {"type": "array", "items": {
        "type": "object",
        "properties": {"speaker": {"type": "integer"}, "name": {"type": "string"}, "evidence": {"type": "string"}},
        "required": ["speaker", "name", "evidence"], "additionalProperties": False}}},
    "required": ["speakers"], "additionalProperties": False,
}


def guess_names(transcript: str, attendees: list[str], model: str, client=None) -> dict[str, str]:
    from .summarize import FALLBACK_BETA, _client
    client = client or _client()
    user = (f"<attendees>\n{chr(10).join(attendees) or '(not known)'}\n</attendees>\n\n"
            f"<transcript>\n{transcript}\n</transcript>")
    with client.beta.messages.stream(
        model=model, max_tokens=8000, system=NAMES_SYSTEM,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": NAMES_SCHEMA}},
        betas=[FALLBACK_BETA], fallbacks="default",
    ) as stream:
        response = stream.get_final_message()
    if response.stop_reason != "end_turn":
        return {}
    text = next(b.text for b in response.content if b.type == "text")
    return {str(int(x["speaker"])): x["name"].strip() for x in json.loads(text)["speakers"] if x["name"].strip()}


def identify(folder: Path, cfg, runner=None, namer=None) -> dict:
    """Split the other voices in a finished meeting and name them. Writes
    speakers.json; returns it. Safe to call again (e.g. from the meeting page)."""
    from .audio import read_wav_channels
    from .config import write_json
    from .transcribe import load_transcript_text
    wav, tr = folder / "audio.wav", folder / "transcript.md"
    if not wav.exists() or not tr.exists():
        raise ValueError("this meeting has no audio to tell voices apart")
    transcript = tr.read_text(encoding="utf-8")
    left, right, _ = read_wav_channels(wav)
    rows = _parse(transcript)
    if len(right) and float(np.abs(right).mean()) >= 1.0 and any(r[2] == "Others" for r in rows):
        channel, who = "system", "Others"
    elif any(r[2] == "" for r in rows):
        channel, who = "mic", ""          # a phone recording: everyone on one microphone
    else:
        raise ValueError("there are no other speakers in this meeting")
    duration = max(len(left), len(right)) / RATE
    with _RUN_LOCK:  # one at a time: it uses most of the processor
        t0 = time.monotonic()
        segments = (runner or _run_worker)(wav, channel, duration)
        log.info("Told %d voice(s) apart in %s in %.0f s.", len({s[2] for s in segments}), folder.name,
                 time.monotonic() - t0)
    data = {"version": 1, "who": who, "channel": channel, "segments": segments,
            "lines": assign(transcript, segments, who), "names": {}}
    write_json(folder / "speakers.json", data)
    if data["lines"] and len({k for k in data["lines"].values()}) >= 1:
        try:
            meta = json.loads((folder / "meta.json").read_text()) if (folder / "meta.json").exists() else {}
            attendees = (meta.get("event") or {}).get("attendees") or []
            text = labelled_transcript(folder, load_transcript_text(tr))
            data["names"] = (namer or guess_names)(text, attendees, cfg.claude_model)
            write_json(folder / "speakers.json", data)
        except Exception as exc:  # numbered speakers are still useful
            log.warning("naming speakers failed: %s", exc)
    return data


def _run_worker(wav: Path, channel: str, duration: float) -> list:
    ensure_models()
    out = wav.parent / "speakers.part.json"
    threads = max(1, min(8, (os.cpu_count() or 4) - 2))
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    from .whisperproc import worker_log_path
    with open(worker_log_path(), "ab") as logf:
        r = subprocess.run([sys.executable, "-m", "meetnotes.speakers", str(wav), channel, str(out), str(threads)],
                           stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, creationflags=flags,
                           timeout=max(600, duration * 1.5))
    if r.returncode != 0 or not out.exists():
        raise RuntimeError(f"voice separation stopped (exit code {r.returncode})")
    segs = json.loads(out.read_text())
    out.unlink(missing_ok=True)
    return [tuple(s) for s in segs]


def identify_in_background(folder: Path, cfg) -> threading.Thread:
    from .session import _update_meta

    def run():
        try:
            _update_meta(folder, speakers_status="running", speakers_error=None)
            identify(folder, cfg)
            _update_meta(folder, speakers_status="done")
        except ValueError as exc:  # nothing to do here (no audio, nobody else spoke)
            _update_meta(folder, speakers_status="skipped", speakers_error=str(exc)[:300])
        except Exception as exc:
            log.warning("Telling voices apart failed for %s: %s", folder.name, exc)
            _update_meta(folder, speakers_status="failed", speakers_error=str(exc)[:300])
    t = threading.Thread(target=run, daemon=True, name=f"speakers-{folder.name}")
    t.start()
    return t


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
