"""Offline LAION voice-tagging-whisper inference for a manifest of listening windows.

Use these public Hugging Face snapshots (both cards declare Apache-2.0):

* <root>/model: laion/voice-tagging-whisper @ dc223dda0fabb29a90a9d8c16b1e8ae5ff0988fe
  (model.safetensors, config.json, generation_config.json).
* <root>/processor: openai/whisper-small @ 973afd24965f72e36ca33b3055d56a652f456b4d
  (preprocessor_config, added_tokens, normalizer, special_tokens_map, tokenizer,
  tokenizer_config, vocab JSON files and merges.txt). No OpenAI weights needed.

The CLI reads 16 kHz mono windows locally. Tags describe the model's impression
of the mix. They do not prove that speech is present, measure speaker identity,
or give a calibrated cross-language score. The LAION card lists English.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import time
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
MAX_SAMPLES = 30 * SAMPLE_RATE
MAX_NEW_TOKENS = 256
DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "models" / "asmr_eval" / "tagging"

# Labels can change position, repeat, or cover multiple attributes. Match only
# descriptive words we can identify, and retain the complete sequence alongside.
_PATTERNS = {
    "phonation": r"\b(?:voice|vocal|phonation|falsetto|hoarse|raspy|creaky)\b",
    "airflow": r"\b(?:airflow|breath\w*|pressed|gasp\w*|sigh\w*)\b",
    "whisper": r"\b(?:asmr|whisper\w*)\b",
    "loudness": r"\b(?:loud\w*|quiet\w*|soft\w*|whispered|shout\w*|scream\w*)\b",
    "intonation": r"\b(?:intonation|prosod\w*|monoton\w*|dynamic\w*|pitch)\b",
    "delivery": r"\b(?:style|delivery|tone|speaking|crying|whispering|shouting|screaming)\b",
    "naturalness": r"\b(?:un)?natural\w*\b",
    "articulation": r"\b(?:articulation|(?:dis)?fluent|halting)\b",
}


def parse_tags(raw: str) -> dict:
    """Keep decoded text exactly. Attribute lists are overlapping keyword views."""
    tags = [part.strip() for part in raw.split(",") if part.strip()]
    attributes = {
        key: [tag for tag in tags if re.search(pattern, tag, re.IGNORECASE)]
        for key, pattern in _PATTERNS.items()
    }
    return {"raw": raw, "tags": tags, "attributes": attributes}


def _read_window(path: Path) -> np.ndarray:
    import soundfile as sf

    with sf.SoundFile(path) as file:
        if file.samplerate != SAMPLE_RATE or file.channels != 1:
            raise ValueError("Expected 16 kHz mono input without a second downmix or resample")
        if not 0 < file.frames <= MAX_SAMPLES:
            raise ValueError("Supply a nonempty window of at most 30 seconds")
        pcm = file.read(dtype="float32")
    if not np.isfinite(pcm).all():
        raise ValueError("Audio must contain finite samples")
    return pcm


class VoiceTagger:
    """Greedy local safetensors decoding, one window at a time."""

    def __init__(self, root: Path = DEFAULT_ROOT, *, device: str = "cpu"):
        import torch
        import transformers
        from transformers import WhisperForConditionalGeneration, WhisperProcessor

        self._torch = torch
        if device not in {"cpu", "cuda"}:
            raise ValueError("device must be cpu or cuda")
        if device == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA unavailable, use --device cpu")
        self.device = device
        self.dtype = torch.float16 if device == "cuda" else torch.float32
        root = Path(root).resolve()
        model_path = root / "model"
        processor_path = root / "processor"
        if not model_path.is_dir() or not processor_path.is_dir():
            raise FileNotFoundError(f"Missing local model or processor in {root}")
        self.processor = WhisperProcessor.from_pretrained(processor_path, local_files_only=True)
        self.model = (
            WhisperForConditionalGeneration.from_pretrained(
                model_path, local_files_only=True, use_safetensors=True
            )
            .to(device=device, dtype=self.dtype)
            .eval()
        )
        self.metadata = {
            "model": "laion/voice-tagging-whisper",
            "processor": "openai/whisper-small",
            "device": device,
            "precision": str(self.dtype).removeprefix("torch."),
            "gpu": torch.cuda.get_device_name() if device == "cuda" else None,
            "torch": str(torch.__version__),
            "transformers": transformers.__version__,
            "python": platform.python_version(),
            "threads": torch.get_num_threads(),
            "max_new_tokens": MAX_NEW_TOKENS,
            "do_sample": False,
            "attention_mask": True,
            "input": "16 kHz mono, no gain changes, zero padded to 30 s",
        }
        manifest = root / "manifest.json"
        if manifest.is_file():
            self.metadata["source"] = json.loads(manifest.read_text(encoding="utf-8"))

    def infer(self, pcm: np.ndarray) -> dict:
        if pcm.ndim != 1 or not 0 < pcm.size <= MAX_SAMPLES or not np.isfinite(pcm).all():
            raise ValueError("Expected finite mono samples, duration in (0, 30] s")
        start = time.perf_counter()
        with self._torch.inference_mode():
            inputs = self.processor(
                pcm, sampling_rate=SAMPLE_RATE, return_tensors="pt", return_attention_mask=True
            )
            generate_start = time.perf_counter()
            generated = self.model.generate(
                inputs.input_features.to(device=self.device, dtype=self.dtype),
                attention_mask=inputs.attention_mask.to(device=self.device),
                max_new_tokens=MAX_NEW_TOKENS,
                do_sample=False,
            ).cpu()
            generate_end = time.perf_counter()
            raw = self.processor.batch_decode(generated, skip_special_tokens=True)[0]
        return {
            **parse_tags(raw),
            "tokens": generated[0].tolist(),
            "preprocess_s": round(generate_start - start, 6),
            "generate_s": round(generate_end - generate_start, 6),
            "elapsed_s": round(time.perf_counter() - start, 6),
        }


def evaluate(
    items: list[dict], tagger: VoiceTagger, *, repeats: int = 2, progress_every: int = 0
) -> dict:
    """Run independent forward passes, keeping disagreeing outputs and failed rows visible."""
    if repeats < 1:
        raise ValueError("repeats must be positive")
    ids = [entry["id"] for entry in items]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate item IDs in manifest")
    start = time.perf_counter()
    rows = []
    for entry in items:
        row = {k: entry[k] for k in ("id", "kind", "ref_id") if k in entry}
        rows.append(row)
        try:
            pcm = _read_window(Path(entry["path"]))
            row["duration_s"] = pcm.size / SAMPLE_RATE
            row["silent"] = not bool(np.any(pcm))
            row["pcm_sha256"] = hashlib.sha256(pcm.astype("<f4", copy=False)).hexdigest()
            row.update(tagger.infer(pcm))
            if not row["tags"]:
                raise ValueError("No voice tags generated")
            if repeats > 1:
                row["repeat_runs"] = []
                for _ in range(1, repeats):
                    row["repeat_runs"].append(tagger.infer(pcm))
                row["repeat_exact"] = all(
                    r["raw"] == row["raw"] and r["tokens"] == row["tokens"]
                    for r in row["repeat_runs"]
                )
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            row.setdefault("raw", "")
            row.setdefault("tags", [])
            row["error"] = f"{type(exc).__name__}: {exc}"
        if progress_every and (len(rows) % progress_every == 0 or len(rows) == len(items)):
            elapsed = time.perf_counter() - start
            print(f"{len(rows)}/{len(items)} windows in {elapsed:.1f} s", flush=True)
    return {
        "items": rows,
        "repeats": repeats,
        "n_errors": sum("error" in row for row in rows),
        "n_repeat_exact": sum(row.get("repeat_exact", False) for row in rows),
        "elapsed_s": round(time.perf_counter() - start, 6),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--model-root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--repeats", type=int, default=2)
    args = parser.parse_args()
    if args.threads < 1 or args.repeats < 1:
        parser.error("--threads and --repeats must be positive")
    if args.manifest.resolve() == args.output.resolve():
        parser.error("The output must not overwrite the input manifest")
    os.environ.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        TOKENIZERS_PARALLELISM="false",
    )
    start = time.perf_counter()
    import torch

    torch.set_num_threads(args.threads)
    data = args.manifest.read_bytes()
    items = json.loads(data.decode("utf-8-sig"))["items"]
    tagger = VoiceTagger(args.model_root, device=args.device)
    load_s = time.perf_counter() - start
    result = evaluate(items, tagger, repeats=args.repeats, progress_every=10)
    if args.device == "cuda":
        tagger.metadata["peak_allocated_bytes"] = torch.cuda.max_memory_allocated()
    result.update(
        runtime=tagger.metadata,
        manifest_sha256=hashlib.sha256(data).hexdigest(),
        load_s=round(load_s, 6),
        total_s=round(time.perf_counter() - start, 6),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.output.with_suffix(args.output.suffix + ".tmp")
    tmp.write_text(
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
    )
    tmp.replace(args.output)
    print(
        f"{len(items)} windows, {result['n_errors']} errors, "
        f"{result['n_repeat_exact']} exact repeats, {result['total_s']:.2f} s"
    )
    return int(result["n_errors"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
