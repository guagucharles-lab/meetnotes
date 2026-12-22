"""GPU setup: finding NVIDIA's libraries, handing them to the speech worker,
and the one-click install (with a fake pip and a fake Whisper)."""
import json
import sys
import time

import pytest

from meetnotes import gpu, whisperproc as wp
from meetnotes.config import Config


@pytest.fixture
def nvidia(tmp_path, monkeypatch):
    """A site-packages folder with nvidia.cublas and nvidia.cudnn in it."""
    site = tmp_path / "site"
    sub = "bin" if sys.platform == "win32" else "lib"
    for name in ("cublas", "cudnn"):
        (site / "nvidia" / name / sub).mkdir(parents=True)
        (site / "nvidia" / name / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(site))
    for m in [m for m in sys.modules if m == "nvidia" or m.startswith("nvidia.")]:
        monkeypatch.delitem(sys.modules, m)
    return site


def test_finds_libraries_and_tells_the_worker(nvidia):
    assert gpu.libs_installed()
    env = gpu.worker_env({"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/x"})
    key = "PATH" if sys.platform == "win32" else "LD_LIBRARY_PATH"
    assert "cublas" in env[key] and "cudnn" in env[key] and env[key].endswith(("/x", "/usr/bin"))
    assert env["MEETNOTES_CUDA_DIRS"]


def test_nothing_installed_leaves_env_alone(monkeypatch):
    monkeypatch.setattr(gpu, "lib_dirs", lambda: [])
    assert not gpu.libs_installed()
    assert gpu.worker_env({"PATH": "/usr/bin"}) == {"PATH": "/usr/bin"}


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETNOTES_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    from meetnotes import session
    monkeypatch.setattr(session, "_TRANSCRIBERS", {})
    wp.STATE.clear()
    gpu.STATE.update(installing=False, step="", error="")
    return tmp_path


def _wait():
    for _ in range(300):
        if not gpu.STATE["installing"]:
            return
        time.sleep(0.1)


def test_one_click_install_switches_to_the_gpu(state_dir, monkeypatch):
    # Before: the GPU crashed for lack of cuBLAS, so the processor was remembered.
    monkeypatch.setenv("MEETNOTES_FAKE_WHISPER", json.dumps({"crash_on_device": "cuda"}))
    cfg = Config(whisper_model="large-v3-turbo")
    assert wp.run_self_test(cfg)["device"] == "cpu"
    assert wp.info(cfg)["setup"]["fallback"]
    # The libraries arrive: now the GPU works.
    installed = []
    monkeypatch.setenv("MEETNOTES_FAKE_WHISPER", json.dumps({}))
    assert gpu.install_in_background(cfg, pip=installed.extend)
    assert not gpu.install_in_background(cfg, pip=installed.extend)   # one at a time
    _wait()
    assert gpu.STATE["step"] == "done", gpu.STATE
    assert any(p.startswith("nvidia-cudnn-cu12") for p in installed)
    assert wp.last_test(cfg)["device"] == "cuda" and not wp.info(cfg)["setup"]["fallback"]


def test_install_that_still_fails_explains_why(state_dir, monkeypatch):
    monkeypatch.setenv("MEETNOTES_FAKE_WHISPER", json.dumps({"crash_on_device": "cuda"}))
    cfg = Config(whisper_model="large-v3-turbo")
    gpu.install_in_background(cfg, pip=lambda pkgs: None)
    _wait()
    assert gpu.STATE["step"] == "failed" and "GPU didn't work" in gpu.STATE["error"]
    assert wp.last_test(cfg)["ok"]            # still works on the processor
