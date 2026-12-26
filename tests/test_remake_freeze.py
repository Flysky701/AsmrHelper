"""All lock tests use a tiny synthetic project tree and synthetic package metadata."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from src.asmr_remake import freeze


def put(root: Path, name: str, data=b"test\n") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "local"
    common = freeze.common
    for attr, sub in (
        ("ROOT", "."),
        ("MODELS", "models"),
        ("ASR", "models/asr"),
        ("ALIGN", "models/align"),
        ("TTS", "models/tts"),
        ("EXTRA", "models/extra"),
    ):
        monkeypatch.setattr(common, attr, root / sub)
    monkeypatch.setattr(common, "MT", "translate")
    files = [
        "src/asmr_remake/common.py",
        "src/asmr_remake/freeze.py",
        "src/asmr_remake/worker.py",
        "scripts/asmr_replace.py",
        "models/asr/model-1.safetensors",
        "models/asr/model-2.safetensors",
        "models/asr/merges.txt",
        "models/align/preprocessor_config.json",
        "models/align/weights.safetensors",
        "models/tts/tokenizer.json",
        "models/tts/audiovae.pth",
        "models/tts/model.safetensors",
        "models/extra/translate/model.safetensors",
        "models/extra/translate/tokenizer_config.json",
        "models/extra/denoiser.safetensors",
        "models/extra/lib/inworld/voice_isolation/scan.py",
        "models/whisper/large-v3/config.json",
        "models/whisper/large-v3/model.bin",
    ]
    for name in files:
        put(root, name)
    probes = []

    def runtime(exe):
        probes.append(exe)
        return {"python": "3.12.13", "packages": {"torch": "test"}}

    monkeypatch.setattr(freeze, "_runtime", runtime)
    monkeypatch.setattr(freeze, "_observations", lambda: {"free": len(probes)})
    return root, files, probes


def test_snapshot_coverage_and_immutable_lock(project):
    root, files, probes = project
    cfg = {"target": "zh", "options": {"seed": 715, "name": "朗读"}}
    location = root / "out/frozen.json"
    lock = freeze.seal(location, cfg)
    assert list(sorted(lock["files"])) == sorted(files)
    for name in files:
        assert lock["files"][name] == {"bytes": 5, "sha256": freeze.common.sha(root / name)}
    assert set(lock["runtimes"]) == {".venv", ".runtimes/qwen_asr", ".runtimes/voxcpm2"}
    assert {p.parent.parent.relative_to(root).as_posix() for p in probes} == set(lock["runtimes"])
    assert lock["observations"]["free"] == 3
    # Caches, wheels, anonymous audio and reports remain outside the lock.
    for name in (
        "scripts/asmr_blind_listen.py",
        "scripts/report.py",
        "out/report.json",
        "models/tts/.cache/download/config.json",
        "models/tts/doc.md",
        "models/extra/lib/inworld/voice_isolation/__pycache__/scan.pyc",
        "models/extra/archive.whl",
        "models/asr/model.safetensors.part",
        "models/whisper/large-v3/.gitattributes",
        "models/asr/LICENSE",
        "held-out/audio.wav",
    ):
        put(root, name)
    assert freeze.verify(location) == lock
    assert len(probes) == 6
    later = freeze.snapshot(dict(reversed(list(cfg.items()))))
    assert later["observations"] != lock["observations"]
    assert later["fingerprint"] == lock["fingerprint"]
    cfg["options"]["seed"] += 1
    assert lock["config"]["options"]["seed"] == 715
    assert freeze.snapshot(cfg)["fingerprint"] != lock["fingerprint"]
    with pytest.raises(FileExistsError):
        freeze.seal(location, cfg)
    assert json.loads(location.read_text(encoding="utf8")) == lock


@pytest.mark.parametrize(
    "name",
    [
        "src/asmr_remake/worker.py",
        "scripts/asmr_replace.py",
        "models/asr/model-2.safetensors",
        "models/tts/audiovae.pth",
        "models/extra/translate/tokenizer_config.json",
        "models/extra/lib/inworld/voice_isolation/scan.py",
        "models/whisper/large-v3/model.bin",
        "models/extra/denoiser.safetensors",
    ],
)
def test_rehash_even_same_size_and_mtime(project, name):
    root, _, _ = project
    path = root / "lock.json"
    freeze.seal(path, {})
    changed = root / name
    before = changed.stat()
    changed.write_bytes(b"edit\n")
    os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(ValueError, match="fingerprint mismatch") as exc:
        freeze.verify(path)
    assert name in str(exc.value)


def test_new_source_removed_weight_and_runtime_changes(project, monkeypatch):
    root, _, _ = project
    cli = root / "scripts/asmr_replace.py"
    cli.unlink()
    path = root / "lock.json"
    freeze.seal(path, {})
    put(root, "scripts/asmr_replace.py")
    with pytest.raises(ValueError, match="asmr_replace"):
        freeze.verify(path)
    cli.unlink()
    addition = put(root, "src/asmr_remake/extra.py")
    with pytest.raises(ValueError, match="extra.py"):
        freeze.verify(path)
    addition.unlink()
    (root / "models/asr/merges.txt").unlink()
    with pytest.raises(ValueError, match="merges.txt"):
        freeze.verify(path)
    put(root, "models/asr/merges.txt")
    monkeypatch.setattr(freeze, "_runtime", lambda path: {"packages": {"torch": "changed"}})
    with pytest.raises(ValueError, match="qwen_asr"):
        freeze.verify(path)


def test_invalid_lock_and_missing_files(project):
    root, _, probes = project
    path = root / "lock.json"
    data = freeze.seal(path, {"target": "en"})
    data["config"]["target"] = "zh"
    path.write_text(json.dumps(data), encoding="utf8")
    with pytest.raises(ValueError, match="Invalid"):
        freeze.verify(path)
    assert len(probes) == 3
    (root / "models/extra/denoiser.safetensors").unlink()
    with pytest.raises(FileNotFoundError):
        freeze.seal(root / "new.json", {})
    assert not (root / "new.json").exists()


def test_reject_changes_during_snapshot(project, monkeypatch):
    root, _, _ = project

    def change(_):
        put(root, "src/asmr_remake/new.py")
        return {}

    monkeypatch.setattr(freeze, "_runtime", change)
    with pytest.raises(RuntimeError, match="changed while"):
        freeze.seal(root / "lock.json", {})
    assert not (root / "lock.json").exists()


def test_probe_does_not_import_inference_libraries(monkeypatch):
    result = freeze._runtime(Path(sys.executable))
    assert result["python"] == sys.version.split()[0]
    assert result["packages"]["numpy"]
    assert {"voxcpm", "qwen-asr", "faster-whisper", "torch"} <= result["packages"].keys()

    def absent(*args, **kwargs):
        raise subprocess.TimeoutExpired("nvidia-smi", timeout=5)

    monkeypatch.setattr(freeze.subprocess, "run", absent)
    assert freeze._observations()["gpu"] is None


@pytest.mark.parametrize("tts,hymt", [(False, False), (False, True), (True, False), (True, True)])
def test_optional_routes_are_locked_only_when_enabled(project, tts, hymt):
    root, base, _ = project
    voice = "models/qwen3tts/models--Qwen--Qwen3-TTS-12Hz-1.7B-Base"
    mt = "models/extra/Hy-MT2-1.8B"
    q_files = [
        f"{voice}/{n}"
        for n in (
            "model.safetensors",
            "generation_config.json",
            "tokenizer_config.json",
            "speech_tokenizer/config.json",
            "speech_tokenizer/model.safetensors",
        )
    ]
    mt_files = [f"{mt}/{n}" for n in ("model.safetensors", "chat_template.jinja", "config.json")]
    for name in q_files + mt_files:
        put(root, name)
    put(root, voice + "/.cache/something")
    put(root, voice.replace("Base", "CustomVoice") + "/model.safetensors")
    put(root, mt + "/file.part")
    cfg = {"qwen_voice": tts, "hymt": hymt}
    path = root / "lock.json"
    lock = freeze.seal(path, cfg)
    assert set(lock["files"]) == set(base + (q_files if tts else []) + (mt_files if hymt else []))
    assert (".runtimes/qwen_tts" in lock["runtimes"]) == tts
    put(root, q_files[-1], b"new tokenizer")
    put(root, mt_files[1], b"new template")
    if tts or hymt:
        with pytest.raises(ValueError, match="fingerprint mismatch"):
            freeze.verify(path)
    else:
        assert freeze.verify(path) == lock


def test_optional_routes_cannot_lock_incomplete_downloads(project):
    root, _, _ = project
    voice = "models/qwen3tts/models--Qwen--Qwen3-TTS-12Hz-1.7B-Base"
    put(root, voice + "/model.safetensors")
    put(root, voice + "/speech_tokenizer/model.safetensors.part")
    put(root, "models/extra/Hy-MT2-1.8B/model.safetensors.part")
    for route in ("qwen_voice", "hymt"):
        with pytest.raises(FileNotFoundError):
            freeze.seal(root / "lock.json", {route: True})
        assert not (root / "lock.json").exists()


def test_qwen_extra_packages_in_metadata_probe(monkeypatch):
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="{}")

    monkeypatch.setattr(freeze.subprocess, "run", run)
    freeze._runtime(Path(".runtimes/qwen_tts/Scripts/python.exe"))
    freeze._runtime(Path(".runtimes/qwen_asr/Scripts/python.exe"))
    assert "qwen-tts" in commands[0] and "sox" in commands[0]
    assert "qwen-tts" not in commands[1]
