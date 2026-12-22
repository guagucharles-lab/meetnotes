"""NVIDIA GPU for speech recognition.

Whisper on an NVIDIA card is 5-10x faster than on the processor, but it
needs NVIDIA's CUDA libraries (cuBLAS, cuDNN), which neither Windows nor the
graphics driver includes. Without them the speech engine fails ("cublas64_12.dll
is not found") and Meetnotes falls back to the processor.

NVIDIA publishes these libraries as Python packages, so they can go into
Meetnotes' own environment with one click (about 1.3 GB), without a separate
CUDA install. The speech worker is then told where they are.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("meetnotes")

PACKAGES = ["nvidia-cublas-cu12", "nvidia-cudnn-cu12>=9,<10", "nvidia-cuda-runtime-cu12", "nvidia-cuda-nvrtc-cu12"]
_LIB_PKGS = ("nvidia.cublas", "nvidia.cudnn", "nvidia.cuda_runtime", "nvidia.cuda_nvrtc")

STATE: dict = {"installing": False, "step": "", "error": ""}
_lock = threading.Lock()
_present: bool | None = None


def lib_dirs() -> list[Path]:
    """Folders holding the CUDA libraries installed as Python packages."""
    sub = "bin" if sys.platform == "win32" else "lib"
    out = []
    for name in _LIB_PKGS:
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            spec = None
        for loc in (spec.submodule_search_locations or []) if spec else []:
            d = Path(loc) / sub
            if d.is_dir():
                out.append(d)
    return out


def libs_installed() -> bool:
    names = {d.parent.name for d in lib_dirs()}
    return {"cublas", "cudnn"} <= names


def worker_env(env: dict) -> dict:
    """Let the speech worker find the libraries (it reads these at start)."""
    dirs = [str(d) for d in lib_dirs()]
    if not dirs:
        return env
    key = "PATH" if sys.platform == "win32" else "LD_LIBRARY_PATH"
    env[key] = os.pathsep.join(dirs + ([env[key]] if env.get(key) else []))
    env["MEETNOTES_CUDA_DIRS"] = os.pathsep.join(dirs)
    return env


def add_dll_dirs() -> None:
    """In the worker on Windows: Python doesn't search PATH for DLLs that an
    extension loads, so add the folders explicitly before CTranslate2 starts."""
    if sys.platform != "win32":
        return
    for d in (os.environ.get("MEETNOTES_CUDA_DIRS") or "").split(os.pathsep):
        if d and os.path.isdir(d):
            try:
                os.add_dll_directory(d)
            except OSError:
                pass


def gpu_present(refresh: bool = False) -> bool:
    """Is there an NVIDIA GPU with a working driver? Asked in a separate
    process, like everything that loads CTranslate2."""
    global _present
    if _present is not None and not refresh:
        return _present
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        r = subprocess.run([sys.executable, "-c", "import ctranslate2; print(ctranslate2.get_cuda_device_count())"],
                           capture_output=True, text=True, timeout=60, creationflags=flags)
        _present = r.returncode == 0 and r.stdout.strip().isdigit() and int(r.stdout.strip()) > 0
    except (OSError, subprocess.TimeoutExpired):
        _present = False
    return _present


def status(cfg) -> dict:
    from .whisperproc import state
    with _lock:
        st = dict(STATE)
    st.update(present=gpu_present(), libs=libs_installed(), device=state().get("device", ""),
              wanted=cfg.whisper_device in ("auto", "cuda"))
    return st


def install_in_background(cfg, pip=None) -> bool:
    """Download the libraries into this environment, then try the GPU again."""
    with _lock:
        if STATE["installing"]:
            return False
        STATE.update(installing=True, step="downloading", error="", started=time.time())

    def run():
        try:
            (pip or _pip_install)(PACKAGES)
            with _lock:
                STATE["step"] = "testing"
            from .whisperproc import reset, run_self_test
            reset(cfg)                       # forget "use the processor" from before
            res = run_self_test(cfg)
            if not res.get("ok"):
                raise RuntimeError(res.get("error") or "speech test failed")
            if res.get("device") != "cuda":
                from .whisperproc import info
                why = (info(cfg).get("setup") or {}).get("reason") or "unknown reason"
                raise RuntimeError(f"the libraries are installed, but the GPU didn't work: {why}")
            with _lock:
                STATE.update(step="done")
            log.info("GPU speech recognition is on.")
        except Exception as exc:
            log.warning("GPU setup failed: %s", exc)
            with _lock:
                STATE.update(step="failed", error=str(exc)[:400])
        finally:
            with _lock:
                STATE["installing"] = False
    threading.Thread(target=run, daemon=True, name="gpu-install").start()
    return True


def _pip_install(packages: list[str]) -> None:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    r = subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", "--quiet", *packages],
                       capture_output=True, text=True, timeout=3600, creationflags=flags)
    if r.returncode != 0:
        tail = (r.stderr or r.stdout).strip().splitlines()[-3:]
        raise RuntimeError("download failed: " + " ".join(tail)[:300])
    importlib.invalidate_caches()
