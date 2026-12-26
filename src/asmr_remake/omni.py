"""Opt-in, local OmniVoice inference for non-commercial development.

Launch in a fresh .venv worker. The separate Transformers 5 overlay must not
leak into any ASR or translation process. The official checkpoint is CC BY-NC.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict
import math
import os
from pathlib import Path
import random
import sys

import numpy as np
from scipy import signal

from .analysis_audio import link
from .common import EXTRA, LANGUAGES, ROOT, SR, pcm_sha, save_audio, sha, sound
from .generate import tts_text
from .prosody import analyze_prosody

MODEL_NAME = "k2-fsa/OmniVoice"
MODEL_REVISION = "3fc979d1cd72492cd679c5ac2611e0d7ac047ba1"
MODEL_DIR = EXTRA / "OmniVoice"
LIB = ROOT / ".tmp" / "asmr-bench" / "omni" / "lib"
_RATE = 24_000
_HOP = 960
_FPS = _RATE // _HOP


def _load(torch, device):
    for path in (MODEL_DIR, MODEL_DIR / "audio_tokenizer"):
        for name in ("config.json", "model.safetensors"):
            if not (path / name).is_file():
                raise FileNotFoundError(path / name)
    if not (LIB / "omnivoice").is_dir():
        raise FileNotFoundError(f"Missing isolated OmniVoice runtime at {LIB}")
    for name in ("huggingface_hub", "transformers", "omnivoice"):
        module = sys.modules.get(name)
        if module is not None and not Path(module.__file__).resolve().is_relative_to(LIB):
            raise RuntimeError(f"Start a fresh OmniVoice worker before importing {name}")
    if str(LIB) not in sys.path:
        sys.path.insert(0, str(LIB))
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
    from omnivoice import OmniVoice, OmniVoiceGenerationConfig

    cpu_bf16 = getattr(getattr(torch, "cpu", None), "_is_avx512_bf16_supported", lambda: False)
    dtype = torch.bfloat16 if device == "cuda" or cpu_bf16() else torch.float32
    model = OmniVoice.from_pretrained(
        str(MODEL_DIR), device_map="cuda:0" if device == "cuda" else "cpu",
        dtype=dtype, attn_implementation="sdpa", local_files_only=True, load_asr=False,
    )
    codec = model.audio_tokenizer.config
    if (model.sampling_rate, codec.hop_length, codec.frame_rate) != (_RATE, _HOP, _FPS):
        raise RuntimeError("Unexpected OmniVoice codec timing")
    return model, OmniVoiceGenerationConfig, str(dtype)


def synthesizer(torch, device, config):
    """Condition each take on exactly its source sentence and its transcript."""
    steps = int(config.get("omni_steps", 32))
    if steps <= 0:
        raise ValueError("Expected positive omni_steps")
    model, generation_config, dtype = _load(torch, device)
    # Upstream 0.2.1 adds padding even when postprocess_output is disabled.
    settings = generation_config(
        num_step=steps, preprocess_prompt=False, postprocess_output=False,
        pad_duration=0.0, fade_duration=0.0,
    )

    def call(task):
        target = task["target"]
        if target not in LANGUAGES or target not in model.supported_language_ids():
            raise ValueError("Unsupported target language")
        spoken = tts_text(task["text"], target)
        ref_text = (task.get("prompt_text") or "").strip()
        if not ref_text:
            raise ValueError("OmniVoice requires a source transcript")
        duration = float(task["speech_s"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Expected positive speech_s")
        if duration > settings.audio_chunk_threshold:
            raise ValueError("Divide long speech before single-utterance generation")
        # The model quantizes duration down to whole codec frames. Never correct
        # an off-grid request by stretching, clipping or padding the output.
        frames = max(1, int(duration * _FPS))
        output = Path(task["output"])
        if any(
            output.resolve() == Path(task[k]).resolve()
            for k in ("source", "guide", "prompt_audio", "reference")
            if task.get(k)
        ):
            raise ValueError("Refusing to overwrite a source recording")
        if task.get("prompt_sha256") and sha(Path(task["prompt_audio"])) != task["prompt_sha256"]:
            raise ValueError("Extra voice reference changed")
        ref = link(sound(Path(task["prompt_audio"])))
        if len(ref) < SR // _FPS or np.max(np.abs(ref)) < 1e-7:
            raise ValueError("Empty or too short voice reference")
        prompt_hash = pcm_sha(ref)
        seed = int(task["seed"])
        random.seed(seed)
        np.random.seed(seed % (2**32))
        torch.manual_seed(seed)
        conditioning = nullcontext()
        if task.get("strategy") == "omni_dual":
            from .conditioning import paired
            conditioning = paired(torch, model, task)
        with torch.inference_mode(), conditioning:
            out = model.generate(
                text=spoken, language=target, duration=duration,
                ref_audio=(torch.from_numpy(ref), SR), ref_text=ref_text,
                generation_config=settings, normalize_text=False,
            )
        if len(out) != 1:
            raise ValueError("Unexpected OmniVoice batch size")
        native = np.asarray(out[0], dtype="f")
        if (
            native.shape != (frames * _HOP,)
            or not np.isfinite(native).all()
            or np.max(np.abs(native)) < 1e-6
        ):
            raise ValueError("Unusable OmniVoice take or unexpected duration")
        wave = signal.resample_poly(native, SR // _RATE, 1).astype("f")
        features = analyze_prosody(wave, SR)
        quality = {
            "sample_peak": float(np.max(np.abs(wave))),
            "overload_samples": int(np.count_nonzero(np.abs(wave) > 1)),
            "rms_dbfs": 10 * math.log10(float(np.mean(wave.astype("f8") ** 2))),
            "duration_ratio": len(wave) / SR / duration,
            "active_s": features["active_s"],
            "whisper_probability": features["whisper_probability"],
            "voiced_ratio": features["voiced_ratio"],
        }
        save_audio(output, wave)
        return dict(
            model=MODEL_NAME, model_revision=MODEL_REVISION, strategy=task.get("strategy","omni_icl"),
            spoken=spoken, seed=seed, dtype=dtype,
            params=dict(**asdict(settings), language=target, duration=duration,
                        normalize_text=False, load_asr=False),
            prompt_pcm_sha256=prompt_hash, speaker_pcm_sha256=prompt_hash,
            native_rate=_RATE, native_pcm_sha256=pcm_sha(native),
            codec_frames=frames, codec_fps=_FPS, sample_rate=SR,
            seconds=len(wave) / SR, pcm_sha256=pcm_sha(wave),
            likely_truncated=False, quality=quality,
        )

    return call
