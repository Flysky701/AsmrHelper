"""Offline AutoPCP multilingual v2 for already prepared 16 kHz mono speech pairs.

Use python -m src.asmr_eval.autopcp --download to fetch the public weights.
Then use python -m src.asmr_eval.autopcp --manifest manifest.json --out results.json.
Scoring is offline. Requires torch >= 2.6, transformers 4.57.x, numpy and
soundfile. Manifest items contain id, ref_id, path and optionally kind.

AutoPCP-multilingual-v2, FAIR at Meta, 2023, CC BY-NC 4.0. Its prediction of
prosodic similarity is an unbounded regression. Self pairs and non-speech
controls are diagnostics. Neither can establish successful speech replacement.
See https://arxiv.org/pdf/2312.05187#page=108 (model card, Appendix G).
Reference implementation and official configuration:
https://github.com/facebookresearch/stopes/tree/main/stopes/eval/auto_pcp
https://github.com/facebookresearch/stopes/blob/main/stopes/pipelines/bitext/conf/compare_audios/AutoPCP_multilingual_v2.yaml
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import tempfile
import time
import urllib.request
import zipfile
from collections import Counter
from importlib.metadata import version
from pathlib import Path

import numpy as np
import soundfile as sf

MODEL_DIR = Path(__file__).resolve().parents[2] / "models/asmr_eval/autopcp"
NAME = "AutoPCP-multilingual-v2"
ARCHIVE = f"https://dl.fbaipublicfiles.com/speech_expressivity_evaluation/{NAME}.zip"
ARCHIVE_SHA256 = "f14c0ee1682d3ac87266e02ed48c8098e4e2b3ead74f30d4104098858df32227"
ENCODER = "facebook/wav2vec2-large-xlsr-53"
REVISION = "c3f9d884181a224a6ac87bf8885c84d1cff3384f"
LAYER = 9
RATE = 16_000
WEIGHTS = {
    "model.config": "4d91ef96aff375027883f89da03e341e0431984beb8ea59dd00dd7d645b02380",
    "model.pt": "e45fca381fd09abae9d295b68eaa0eee0c16611cabeb00f465f8630b47bbc42d",
    "config.json": "48576e4a1b0f02c7770f57e236747169459db9a8b9a529bbd7a58bbbf52c45b5",
    "preprocessor_config.json": "a2254a5b58f72cd4de3632f8eee64f3f098b7c1402128d2f419e7d00ae13e335",
    "pytorch_model.bin": "314340227371a608f71adcd5f0de5933824fe77e55822aa4b24dba9c1c364dcb",
}


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require_digest(path: Path, expected: str) -> None:
    if digest(path) != expected:
        raise ValueError(f"Unexpected SHA-256 for {path.name}")


def fetch(url: str, dest: Path, expected: str):
    with urllib.request.urlopen(url, timeout=600) as response, dest.open("wb") as dst:
        shutil.copyfileobj(response, dst, 1024 * 1024)
    require_digest(dest, expected)


def download(directory: Path) -> None:
    """Explicit opt-in. Verify both the archive and the exact files before loading."""
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        archive = Path(tmp, "comparator.zip")
        for name, expected in WEIGHTS.items():
            final = directory / name
            if final.exists():
                require_digest(final, expected)
                continue
            stage = Path(tmp, name)
            if name.startswith("model."):
                if not archive.exists():
                    fetch(ARCHIVE, archive, ARCHIVE_SHA256)
                with zipfile.ZipFile(archive) as bundle:
                    stage.write_bytes(bundle.read(name))
                require_digest(stage, expected)
            else:
                url = f"https://huggingface.co/{ENCODER}/resolve/{REVISION}/{name}"
                fetch(url, stage, expected)
            stage.rename(final)


def read_audio(path: Path) -> np.ndarray:
    samples, rate = sf.read(path, dtype="float32", always_2d=False)
    if rate != RATE or samples.ndim != 1:
        raise ValueError("Expected a 16 kHz mono signal")
    # XLSR needs at least one valid convolution frame.
    if len(samples) < 400 or not np.isfinite(samples).all():
        raise ValueError("Signal is too short or contains non-finite samples")
    return samples


class AutoPCP:
    """Local inference adapter for the released Meta comparator and XLSR-53."""

    def __init__(self, directory: Path = MODEL_DIR, device: str = "cpu"):
        import torch
        from transformers import Wav2Vec2FeatureExtractor, Wav2Vec2Model

        for name, expected in WEIGHTS.items():
            require_digest(directory / name, expected)
        self.feature = Wav2Vec2FeatureExtractor.from_pretrained(directory, local_files_only=True)
        encoder, info = Wav2Vec2Model.from_pretrained(
            directory,
            local_files_only=True,
            use_safetensors=False,
            output_loading_info=True,
            weights_only=True,
        )
        if info["missing_keys"] or info["mismatched_keys"]:
            raise RuntimeError("Incomplete input encoder")
        # One extra layer keeps state 9 before the final layer normalization.
        encoder.encoder.layers = encoder.encoder.layers[: LAYER + 1]
        self.encoder = encoder.eval().to(device)
        self.device = device
        cfg = torch.load(directory / "model.config", weights_only=True, map_location="cpu")
        if cfg["input_form"] != "qe" or not cfg["norm_emb"] or cfg["activation"] != "TANH":
            raise ValueError("Expected the normalized v2 QE comparator")
        self.weights = torch.load(directory / "model.pt", weights_only=True, map_location=device)

    def embed(self, samples: list[np.ndarray]):
        """Match Stopes masking and frame pooling before L2 normalization."""
        import torch

        with torch.inference_mode():
            batch = self.feature(samples, sampling_rate=RATE, padding=True, return_tensors="pt")
            batch = batch.to(self.device)
            result = self.encoder(**batch, output_hidden_states=True)
            states = result.hidden_states[LAYER]
            mask = self.encoder._get_feature_vector_attention_mask(
                states.size(1), batch["attention_mask"], add_adapter=False
            )
            pooled = (states * mask.unsqueeze(-1)).mean(dim=1)
            return torch.nn.functional.normalize(pooled).cpu()

    def compare(self, ref, other) -> tuple[float, float, float]:
        """Average the first regression output in both directions without clipping."""
        import torch
        from torch.nn.functional import linear

        with torch.inference_mode():
            src = torch.stack((ref, other)).to(self.device)
            tgt = src.flip(0)
            values = torch.cat((src, tgt, src * tgt, (src - tgt).abs()), dim=1)
            # During evaluation, dropout is off. The released weights have 3
            # tanh hidden layers and a linear head with 5 regression outputs.
            for i in (1, 4, 7, 10):
                values = linear(
                    values, self.weights[f"mlp.{i}.weight"], self.weights[f"mlp.{i}.bias"]
                )
                if i != 10:
                    values = torch.tanh(values)
            pair = values[:, 0].cpu()
            if not torch.isfinite(pair).all():
                raise ValueError("Non-finite prediction")
            return pair.mean().item(), pair[0].item(), pair[1].item()


def score_once(items: list[dict], model: AutoPCP, root: Path) -> list[dict]:
    """Encode every item once. A broken reference also invalidates its dependents."""
    vectors, rows = {}, {}
    for entry in items:
        ident = entry["id"]
        if not isinstance(ident, str) or not ident or ident in rows:
            raise ValueError("Expected unique, nonempty item ids")
        kind = entry.get("kind", "mix")
        ref = entry["ref_id"]
        role = "control" if kind == "control" else ("self" if ident == ref else "comparison")
        row = {"id": ident, "ref_id": ref, "kind": kind, "role": role, "score": None}
        rows[ident] = row
        try:
            path = root / entry["path"]
            if entry.get("sha256"):
                require_digest(path, entry["sha256"])
            samples = read_audio(path)
            row["pcm_sha256"] = hashlib.sha256(samples.astype("<f4", copy=False)).hexdigest()
            if entry.get("pcm_sha256") and entry["pcm_sha256"] != row["pcm_sha256"]:
                raise ValueError("Unexpected PCM SHA-256")
            vectors[ident] = model.embed([samples])[0]
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"
    for ident, row in rows.items():
        ref = row["ref_id"]
        if "error" in row:
            continue
        if ref not in vectors:
            row["error"] = f"Reference missing or invalid: {ref}"
            continue
        try:
            row["score"], row["forward"], row["reverse"] = model.compare(
                vectors[ref], vectors[ident]
            )
        except (ValueError, RuntimeError) as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"
    return list(rows.values())


def evaluate(items: list[dict], model: AutoPCP, *, root: Path, repeats: int = 2) -> dict:
    if not items or repeats < 1:
        raise ValueError("Expected non-empty manifest items and at least one pass")
    elapsed, rows, deltas = [], [], []
    for turn in range(repeats):
        begin = time.perf_counter()
        current = score_once(items, model, root)
        elapsed.append(time.perf_counter() - begin)
        if turn == 0:
            rows = current
            continue
        for first, later in zip(rows, current, strict=True):
            if first.get("pcm_sha256") != later.get("pcm_sha256"):
                raise ValueError(f"Audio changed during evaluation: {first['id']}")
            if first.get("error") != later.get("error"):
                first["error"] = "Inconsistent inference failure across repeats"
                first["score"] = None
            if first["score"] is not None:
                delta = abs(later["score"] - first["score"])
                first["repeat_max_abs_diff"] = max(first.get("repeat_max_abs_diff", 0), delta)
                deltas.append(delta)
    return {
        "items": rows,
        "counts": dict(Counter(row["role"] for row in rows)),
        "n_errors": sum(row["score"] is None for row in rows),
        "elapsed_s": elapsed,
        "repeats": repeats,
        "repeat_max_abs_diff": max(deltas, default=None),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=MODEL_DIR)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--output", "--out", type=Path)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument(
        "--download",
        action="store_true",
        help="Only fetch and verify the fixed, public model files",
    )
    args = parser.parse_args(argv)
    if args.download:
        if args.manifest or args.output:
            parser.error("--download takes no audio inputs or result file")
        download(args.model_dir)
        return
    if not args.manifest or not args.output:
        parser.error("provide --manifest and --output to run inference")
    if args.output.resolve() == args.manifest.resolve():
        parser.error("results must be written separately from the manifest")
    if args.threads < 1 or args.repeats < 1:
        parser.error("--threads and --repeats must be positive")

    import torch

    torch.set_num_threads(args.threads)
    data = args.manifest.read_bytes()
    items = json.loads(data.decode("utf-8-sig"))["items"]
    begin = time.perf_counter()
    model = AutoPCP(args.model_dir, args.device)
    load_time = time.perf_counter() - begin
    result = evaluate(items, model, root=args.manifest.parent, repeats=args.repeats)
    result.update(
        model=NAME,
        comparator_url=ARCHIVE,
        comparator_license="CC-BY-NC-4.0",
        encoder=ENCODER,
        encoder_revision=REVISION,
        encoder_license="Apache-2.0",
        weights_sha256=WEIGHTS,
        manifest_sha256=hashlib.sha256(data).hexdigest(),
        implementation_sha256=digest(Path(__file__)),
        layer=LAYER,
        symmetric=True,
        batch_size=1,
        device=args.device,
        threads=args.threads,
        load_s=load_time,
        sample_rate=RATE,
        versions={lib: version(lib) for lib in ("torch", "transformers", "soundfile", "numpy")},
    )
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {k: result[k] for k in ("counts", "n_errors", "elapsed_s", "repeat_max_abs_diff")}
        )
    )
    if result["n_errors"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
