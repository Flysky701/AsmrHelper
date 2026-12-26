"""AutoPCP tests use generated signals only, with no network calls."""

import hashlib
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from src.asmr_eval import autopcp


def tone(hz=270, frames=16000):
    t = np.arange(frames) / 16000
    return (0.11 * np.sin(2 * np.pi * hz * t) * np.sin(np.pi * t) ** 2).astype("float32")


def write_wav(path: Path, audio: np.ndarray):
    sf.write(path, audio, samplerate=16000, subtype="FLOAT")


class FakeModel:
    """Inject a simple deterministic scorer to exercise the manifest adapter."""

    def __init__(self):
        self.calls = 0

    def embed(self, samples):
        self.calls += len(samples)
        return [float(s.max()) for s in samples]

    def compare(self, ref, other):
        return (5 + (ref + other) / 2, 5 + ref, 5 + other)


def test_order_reference_controls_and_errors(tmp_path):
    wave = tone()
    write_wav(tmp_path / "ref.wav", wave)
    write_wav(tmp_path / "other.wav", wave * 0.1)
    items = [
        {"id": "other", "ref_id": "ref", "path": "other.wav", "kind": "mix"},
        {"id": "ref", "ref_id": "ref", "path": str(tmp_path / "ref.wav")},
        {"id": "probe", "ref_id": "ref", "path": "ref.wav", "kind": "control"},
        {"id": "bad", "ref_id": "bad", "path": "bad.wav"},
        {"id": "dependent", "ref_id": "bad", "path": "ref.wav"},
        {"id": "orphan", "ref_id": "unknown", "path": "other.wav"},
    ]
    model = FakeModel()
    report = autopcp.evaluate(items, model, root=tmp_path)
    rows = report["items"]
    assert [x["id"] for x in rows] == [x["id"] for x in items]
    assert rows[0]["forward"] == rows[1]["forward"] > rows[0]["reverse"]
    assert rows[1]["score"] > 5  # no clipping
    assert rows[1]["pcm_sha256"] == hashlib.sha256(wave.astype("<f4")).hexdigest()
    assert report["counts"] == {"comparison": 3, "control": 1, "self": 2}
    assert report["n_errors"] == 3
    assert all(r["score"] is None and r["error"] for r in rows[3:])
    assert model.calls == 10
    assert report["repeat_max_abs_diff"] == 0


def test_duplicate_ids_and_empty_manifest(tmp_path):
    row = {"id": "x", "ref_id": "x", "path": "missing.wav"}
    with pytest.raises(ValueError, match="unique"):
        autopcp.evaluate([row, row], FakeModel(), root=tmp_path)
    with pytest.raises(ValueError, match="empty"):
        autopcp.evaluate([], FakeModel(), root=tmp_path)


@pytest.mark.parametrize("field", ["sha256", "pcm_sha256"])
def test_manifest_integrity_before_inference(tmp_path, field):
    write_wav(tmp_path / "x.wav", tone())
    model = FakeModel()
    row = {"id": "x", "ref_id": "x", "path": "x.wav", field: "0" * 64}
    report = autopcp.evaluate([row], model, root=tmp_path)
    assert report["n_errors"] == 1
    assert "SHA-256" in report["items"][0]["error"]
    assert model.calls == 0


@pytest.mark.parametrize(
    ("audio", "rate"),
    [
        (tone(), 8000),
        (np.stack([tone(), tone()], axis=1), 16000),
        (np.full(16000, np.nan), 16000),
        (tone(frames=399), 16000),
    ],
)
def test_invalid_audio(audio, rate, tmp_path):
    bad = tmp_path / "invalid.wav"
    sf.write(bad, audio, rate, subtype="FLOAT")
    with pytest.raises(ValueError):
        autopcp.read_audio(bad)


def test_bad_model_hash_prevents_download_and_overwrite(tmp_path):
    model = tmp_path / "model.config"
    model.write_bytes(b"wrong file")
    with pytest.raises(ValueError, match="SHA-256"):
        autopcp.download(tmp_path)
    assert model.read_bytes() == b"wrong file"
    assert list(tmp_path.iterdir()) == [model]


@pytest.mark.skipif(
    not all((autopcp.MODEL_DIR / name).is_file() for name in autopcp.WEIGHTS),
    reason="AutoPCP weights not installed locally",
)
def test_real_weights_cpu(tmp_path):
    torch = pytest.importorskip("torch")
    pytest.importorskip("transformers")
    threads = torch.get_num_threads()
    torch.set_num_threads(3)
    try:
        model = autopcp.AutoPCP()
        a, b = tone(), tone(530, frames=12500)
        write_wav(tmp_path / "a.wav", a)
        write_wav(tmp_path / "b.wav", b)
        items = [
            {"id": "a", "ref_id": "a", "path": "a.wav"},
            {"id": "b", "ref_id": "a", "path": "b.wav"},
        ]
        report = autopcp.evaluate(items, model, root=tmp_path)
        assert report["n_errors"] == 0
        assert report["repeat_max_abs_diff"] < 1e-5
        self_pair, pair = report["items"]
        # Stopes compare_audio_pairs, layer 9, symmetrized, single-item batches.
        # Official audio_comparator.py SHA-256:
        # eb9cf05667dbf6610f4a7dfbac63e33e127d59393c6bbcae48726731cb8980d0
        assert self_pair["score"] == pytest.approx(6.0539178848, abs=1e-3)
        assert pair["score"] == pytest.approx(4.0742173195, abs=1e-3)
        assert self_pair["forward"] == pytest.approx(self_pair["reverse"], abs=1e-5)
        assert pair["score"] == pytest.approx((pair["forward"] + pair["reverse"]) / 2)
        # Batch padding must not affect the chosen speech layer or similarity.
        with torch.inference_mode():
            v_a, v_b = model.embed([a, b])
            score, forward, reverse = model.compare(v_b, v_a)
        assert score == pytest.approx(pair["score"], abs=2e-4)
        assert forward == pytest.approx(pair["reverse"], abs=2e-4)
        assert reverse == pytest.approx(pair["forward"], abs=2e-4)
    finally:
        torch.set_num_threads(threads)
