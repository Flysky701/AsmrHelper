"""Offline LAION speech artifact diagnostics on 16 kHz mono evaluation windows.

Use the exact revision below of https://huggingface.co/laion/speech-artifact-detectors
(Apache-2.0). With the Hugging Face CLI, download using
    hf download laion/speech-artifact-detectors --revision 9fba0fdad96e322df0c24321b7b730dbf829a1f2 \
        --local-dir models/asmr_eval/artifacts
Then run python -m src.asmr_eval.artifacts --manifest MANIFEST --output RESULTS.

The official helper crops or right-pads to ten seconds. For short ASMR windows,
scores_native runs the same classifiers without trailing zeros. For long files
both variants cover only the first ten seconds, as reported in each row. These
English podcast classifiers can flag silence, a recording chain, or real ASMR.
Never interpret their scores as calibrated quality grades or causal diagnoses.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import time
from pathlib import Path
from types import ModuleType

import numpy as np
import soundfile as sf

REPO = "laion/speech-artifact-detectors"
REVISION = "9fba0fdad96e322df0c24321b7b730dbf829a1f2"
MODEL_DIR = Path(__file__).resolve().parents[2] / "models" / "asmr_eval" / "artifacts"
SOURCE = "speech_artifact_detector.py"
SOURCE_SHA256 = "d6a709d114b49bf79ad69efd09f8364c66e315b9cfa6259b153e691929549959"
WEIGHT_SHA256 = {
    "stft_classifier": "a9d235acd81d921180134c5314fa122d0cd4789a5d9cc0ee35c96a7deb477456",
    "waveform_1d": "7a7d96b6b97e20b8657f09656c33bd6b3390ca7b6d60b7236eb77f572ea039a2",
    "mel_classifier": "651f363f46f86fd18b02ceaacd66c15941f7b0edde556612fa9f4b7fa38443b4",
    "spectral_denoising": "624226b7769b0a592d44311d4822e645a7a442388841d63c3bf883bac63403ea",
    "pitch_correction": "b94afb093e5ecc67f9da8a10edb6f5befaa5bc7e5504337d07630e416ca408d8",
    "codec_compression": "699ddfa1ed9db7ec37adf3078ef81d1c0ac7c13c860a3689209f24fecc07e98d",
    "comb_filtering": "6431662a1682e564232c257b55e3853a6a0771ef92edc2b6747aafdaea28d3a8",
    "phase_vocoder": "090f2c59d169332d60c2750a1c8fa5a487eee86750b153ad3b534f538895701e",
    "bandwidth_limitation": "48b1397959442fb2b8238bd321987e843597d67e586202cfae9464482001bb20",
    "clipping_distortion": "d500514f6d6bdc41e21e19440d5554e7c9ebc537de383cdec975fed067ee8f84",
}
SR = 16_000
MAX_SAMPLES = 10 * SR
# Four MaxPool2d(2) layers require at least 16 centered mel frames (hop 256).
MIN_NATIVE = 15 * 256


def _verified(path: Path, expected: str) -> bytes:
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"SHA256 mismatch for {path.name} at {REPO}@{REVISION}")
    return data


def _load_official(directory: Path) -> ModuleType:
    """Validate all local files before loading the pinned, reviewed implementation."""
    path = directory / SOURCE
    source = _verified(path, SOURCE_SHA256)
    for name, sha256 in WEIGHT_SHA256.items():
        _verified(directory / f"{name}.pt", sha256)
    # Use precisely the verified bytes. Avoid sys.path changes and stale bytecode.
    api = ModuleType("_laion_speech_artifact_detector")
    api.__file__ = str(path)
    exec(compile(source, str(path), "exec"), api.__dict__)
    return api


def _read_audio(path: str | Path) -> np.ndarray:
    audio, sr = sf.read(path, dtype="float32")
    if sr != SR or audio.ndim != 1:
        raise ValueError("expected 16 kHz mono evaluation input")
    if not audio.size or not np.isfinite(audio).all():
        raise ValueError("empty or non-finite audio")
    return audio


class ArtifactDetectors:
    """Load the ten CNNs once on CPU, with no implicit network requests."""

    def __init__(self, directory: Path = MODEL_DIR):
        self.api = _load_official(directory)
        with self.api.torch.random.fork_rng(devices=[]):
            self.models = self.api.load_all_models(str(directory), device="cpu")
        if self.models.keys() != WEIGHT_SHA256.keys():
            raise RuntimeError("incomplete LAION detector set")

    def _scores(self, wav, samples: int) -> dict[str, float]:
        with self.api.torch.inference_mode():
            scores = {
                name: self.api.score_waveform(model, wav, device="cpu", max_samples=samples)
                for name, model in self.models.items()
            }
        if not all(0.0 <= value <= 1.0 for value in scores.values()):
            raise ValueError("non-finite or out-of-range LAION score")
        return scores

    def score_file(self, path: str | Path) -> dict:
        audio = _read_audio(path)
        n = len(audio)
        wav = self.api.torch.from_numpy(audio)
        start = time.perf_counter()
        scores = self._scores(wav, MAX_SAMPLES)
        primary_s = time.perf_counter() - start
        start = time.perf_counter()
        native = None
        if n >= MAX_SAMPLES:
            native = scores.copy()
        elif n >= MIN_NATIVE:
            native = self._scores(wav, n)
        return {
            "scores": scores,
            "scores_native": native,
            "seconds": n / SR,
            "pad_samples": max(0, MAX_SAMPLES - n),
            "truncated_samples": max(0, n - MAX_SAMPLES),
            "silent": not bool(audio.any()),
            "audio_sha256": hashlib.sha256(audio.tobytes()).hexdigest(),
            "official_s": primary_s,
            "native_extra_s": time.perf_counter() - start,
        }


def _delta(first: dict, repeat: dict, field: str) -> float | None:
    left, right = first[field], repeat[field]
    if left is None and right is None:
        return None
    if not left or not right or left.keys() != right.keys():
        raise ValueError(f"detector set changed between runs for {field}")
    return max(abs(left[key] - right[key]) for key in left)


def _run(items: list[dict], directory: Path) -> tuple[list[dict], dict]:
    start = time.perf_counter()
    detector = ArtifactDetectors(directory)
    loaded = time.perf_counter()
    rows = []
    for item in items:
        try:
            result = detector.score_file(item["path"])
        except (OSError, ValueError, RuntimeError) as exc:
            result = {"scores": {}, "scores_native": None, "error": f"{type(exc).__name__}: {exc}"}
        rows.append({"id": item["id"], **result})
    elapsed = time.perf_counter() - loaded
    seconds = sum(row.get("seconds", 0.0) for row in rows)
    official_s = sum(row.get("official_s", 0.0) for row in rows)
    return rows, {
        "model_load_s": loaded - start,
        "scoring_s": elapsed,
        "official_s": official_s,
        "native_extra_s": sum(row.get("native_extra_s", 0.0) for row in rows),
        "input_s": seconds,
        "rtf": elapsed / seconds if seconds else None,
    }


def evaluate_manifest(manifest: Path, directory: Path = MODEL_DIR) -> dict:
    """Run two independent CPU passes and retain absolute errors and both readings."""
    start = time.perf_counter()
    data = manifest.read_bytes()
    items = json.loads(data)["items"]
    if not isinstance(items, list) or not items:
        raise ValueError("expected non-empty manifest items")
    ids = set()
    for item in items:
        if not all(isinstance(item.get(k), str) and item[k] for k in ("id", "path")):
            raise ValueError("each item must have an id and path")
        if item["id"] in ids:
            raise ValueError(f"duplicate manifest id: {item['id']}")
        ids.add(item["id"])

    import torch
    import torchaudio

    rows, first_timing = _run(items, directory)
    repeated, second_timing = _run(items, directory)
    for row, again in zip(rows, repeated, strict=True):
        if "error" in row or "error" in again:
            row["error"] = row.get("error") or f"repeat failed: {again['error']}"
            continue
        if row["audio_sha256"] != again["audio_sha256"]:
            raise ValueError(f"audio changed between runs for {row['id']}")
        row["max_abs_error"] = _delta(row, again, "scores")
        row["max_abs_error_native"] = _delta(row, again, "scores_native")
        row["repeat_scores"] = again["scores"]
        row["repeat_scores_native"] = again["scores_native"]

    def worst(key: str) -> float | None:
        return max((r[key] for r in rows if r.get(key) is not None), default=None)

    return {
        "model": REPO,
        "revision": REVISION,
        "license": "Apache-2.0",
        "source_sha256": SOURCE_SHA256,
        "weight_sha256": WEIGHT_SHA256,
        "manifest_sha256": hashlib.sha256(data).hexdigest(),
        "protocol": {
            "sr": SR,
            "max_samples": MAX_SAMPLES,
            "min_native_samples": MIN_NATIVE,
            "scores": "official score_waveform, first 10 s, right zero padding",
            "scores_native": "same first 10 s without padding, null below minimum",
            "audio_sha256": "decoded mono float32 samples",
            "direction": "higher indicates stronger detector response, not calibrated for ASMR",
        },
        "environment": {
            "device": "cpu",
            "threads": torch.get_num_threads(),
            "python": platform.python_version(),
            "torch": str(torch.__version__),
            "torchaudio": torchaudio.__version__,
            "numpy": np.__version__,
            "soundfile": sf.__version__,
        },
        "timing": [first_timing, second_timing],
        "total_s": time.perf_counter() - start,
        "errors": sum("error" in r for r in rows),
        "max_abs_error": worst("max_abs_error"),
        "max_abs_error_native": worst("max_abs_error_native"),
        "items": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path, default=MODEL_DIR)
    parser.add_argument("--threads", type=int, default=2)
    args = parser.parse_args()
    if args.threads < 1:
        parser.error("--threads must be positive")
    if args.manifest.resolve() == args.output.resolve():
        parser.error("manifest and output must be separate files")

    import torch

    torch.set_num_threads(args.threads)
    report = evaluate_manifest(args.manifest, args.model_dir)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, allow_nan=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {k: report[k] for k in ("timing", "errors", "max_abs_error", "max_abs_error_native")}
        )
    )
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
