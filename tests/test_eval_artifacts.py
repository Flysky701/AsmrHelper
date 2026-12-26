"""Synthetic controls only. The optional CPU integration check uses offline weights."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from src.asmr_eval import artifacts as art


def _wav(data: np.ndarray, sr: int = art.SR) -> io.BytesIO:
    buffer = io.BytesIO()
    sf.write(buffer, data, sr, format="WAV", subtype="FLOAT")
    buffer.seek(0)
    return buffer


def _manifest(rows: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(read_bytes=lambda: json.dumps({"items": rows}).encode())


@pytest.mark.parametrize(
    "audio,sr",
    [
        (np.zeros(0), art.SR),
        (np.zeros((5, 2)), art.SR),
        (np.zeros(3), 48000),
        (np.array([np.nan]), art.SR),
        (np.array([np.inf]), art.SR),
    ],
)
def test_invalid_audio_is_not_silently_normalized(audio, sr):
    with pytest.raises(ValueError):
        art._read_audio(_wav(audio, sr))


def test_verified_source_rejects_untrusted_bytes():
    payload = SimpleNamespace(name="untrusted.py", read_bytes=lambda: b"raise AssertionError()")
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        art._verified(payload, art.SOURCE_SHA256)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"id": "", "path": "a.wav"}],
        [{"id": "A"}],
        [{"id": "A", "path": "a.wav"}, {"id": "A", "path": "b.wav"}],
    ],
)
def test_invalid_manifest_fails_before_model_load(rows):
    with pytest.raises(ValueError):
        art.evaluate_manifest(_manifest(rows))


@pytest.mark.parametrize(
    "n", [1, art.MIN_NATIVE - 1, art.MIN_NATIVE, art.MAX_SAMPLES, art.MAX_SAMPLES + 1]
)
def test_official_padding_and_native_limit(n):
    detector = object.__new__(art.ArtifactDetectors)
    detector.api = SimpleNamespace(torch=SimpleNamespace(from_numpy=lambda x: x))
    calls = []

    def fake_scores(wav, samples):
        assert len(wav) == n
        calls.append(samples)
        return {"stft_classifier": samples / art.MAX_SAMPLES}

    detector._scores = fake_scores
    result = detector.score_file(_wav(np.zeros(n)))
    assert result["silent"]
    assert result["pad_samples"] == max(0, art.MAX_SAMPLES - n)
    assert result["truncated_samples"] == max(0, n - art.MAX_SAMPLES)
    assert result["scores"] == {"stft_classifier": 1.0}
    assert calls[0] == art.MAX_SAMPLES
    if n < art.MIN_NATIVE:
        assert result["scores_native"] is None
        assert calls == [art.MAX_SAMPLES]
    elif n < art.MAX_SAMPLES:
        assert calls == [art.MAX_SAMPLES, n]
        assert result["scores_native"] == {"stft_classifier": n / art.MAX_SAMPLES}
    else:
        assert calls == [art.MAX_SAMPLES]
        assert result["scores_native"] == result["scores"]


def test_batch_preserves_ids_reports_errors_and_measures_repeat(monkeypatch):
    pytest.importorskip("torch")
    pytest.importorskip("torchaudio")
    runs = iter((0.25, 0.5))

    class FakeDetectors:
        def __init__(self, directory):
            self.value = next(runs)

        def score_file(self, path):
            if path == "bad.wav":
                raise ValueError("invalid audio")
            return {
                "scores": {"a": self.value, "b": 1.0},
                "scores_native": None,
                "audio_sha256": "same",
                "seconds": 1.0,
                "official_s": 0.25,
                "native_extra_s": 0.0,
            }

    monkeypatch.setattr(art, "ArtifactDetectors", FakeDetectors)
    manifest = _manifest([{"id": "a", "path": "bad.wav"}, {"id": "b", "path": "good.wav"}])
    report = art.evaluate_manifest(manifest)
    assert report["errors"] == 1
    assert len(report["timing"]) == 2
    bad, good = report["items"]
    assert bad["id"] == "a" and bad["scores"] == {}
    assert "invalid audio" in bad["error"]
    assert good["id"] == "b" and "error" not in good
    assert good["scores"]["a"] == 0.25 and good["repeat_scores"]["a"] == 0.5
    assert report["max_abs_error"] == good["max_abs_error"] == 0.25
    assert report["max_abs_error_native"] is None
    json.dumps(report, allow_nan=False)


@pytest.mark.skipif(not (art.MODEL_DIR / art.SOURCE).exists(), reason="offline LAION models absent")
def test_cpu_inference_matches_all_ten_official_detectors():
    torch = pytest.importorskip("torch")
    pytest.importorskip("torchaudio")
    old_threads = torch.get_num_threads()
    torch.set_num_threads(2)
    try:
        detector = art.ArtifactDetectors()
        noise = np.random.default_rng(42).normal(0, 0.02, art.MIN_NATIVE).astype("f")
        report = detector.score_file(_wav(noise))
        official = detector.api.score_file_all(detector.models, _wav(noise), device="cpu")
    finally:
        torch.set_num_threads(old_threads)
    assert len(official) == 10
    assert report["scores"].keys() == report["scores_native"].keys() == art.WEIGHT_SHA256.keys()
    assert report["scores"] == pytest.approx(official, abs=1e-6)
    assert all(0 <= score <= 1 for score in report["scores_native"].values())
    assert not report["silent"]
    json.dumps(report, allow_nan=False)
