"""Local Qwen3-TTS Base alternative for whole-utterance synthesis.

qwen_mode="icl" uses the source sentence and its transcript together.
"reference_icl" keeps those acoustic codes and takes the speaker embedding
from the reference. "xvector" supplies that embedding alone as a control.
All modes emit the complete generated take at 48 kHz with no timing edits.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
import math
from pathlib import Path
import random

import numpy as np
from scipy import signal

from .analysis_audio import link
from .common import LANGUAGES, MODELS, SR, pcm_sha, save_audio, sound
from .generate import tts_text
from .prosody import analyze_prosody

MODEL_NAME = "Qwen3-TTS-12Hz-1.7B-Base"
MODEL_DIR = MODELS / "qwen3tts" / ("models--Qwen--" + MODEL_NAME)
_NATIVE_RATE = 24_000
_CODEC_HOP = 1920


def _reference(path: Path):
    # Match the pipeline's smoothly linked ear choice. Pass an in-memory array
    # to the TTS API so an input path can never trigger its URL-loading branch.
    wave = link(sound(path))
    wave = signal.resample_poly(wave, 1, 2).astype("f")
    if len(wave) < 512 or np.max(np.abs(wave)) < 1e-7:
        raise ValueError("Empty or too short voice reference")
    return wave


def _params(duration: float) -> dict:
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Expected positive speech_s")
    # Token rate comes from the bundled codec. This is a generous runaway cap,
    # never a request to time-stretch the waveform or trim it at a word boundary.
    max_tokens = math.ceil((duration * 2.5 + 2) * _NATIVE_RATE / _CODEC_HOP) + 6
    return {
        "max_new_tokens": max_tokens,
        "non_streaming_mode": False,
        "do_sample": True,
        "temperature": 0.84,
        "top_k": 45,
        "top_p": 0.98,
        "repetition_penalty": 1.05,
        "subtalker_dosample": True,
        "subtalker_temperature": 0.88,
        "subtalker_top_k": 50,
        "subtalker_top_p": 1.0,
    }


def _load(torch, device):
    from qwen_tts import Qwen3TTSModel

    cpu_bf16 = getattr(getattr(torch, "cpu", None), "_is_avx512_bf16_supported", lambda: False)
    dtype = torch.bfloat16 if device == "cuda" or cpu_bf16() else torch.float32
    model = Qwen3TTSModel.from_pretrained(
        str(MODEL_DIR),
        device_map="cuda:0" if device == "cuda" else "cpu",
        dtype=dtype,
        attn_implementation="sdpa",
        local_files_only=True,
    )
    return model, str(dtype)


def synthesizer(torch, device, config):
    """Create the callable once per worker. The model import is runtime-local."""
    mode = config.get("qwen_mode", "icl")
    if mode not in {"icl", "reference_icl", "xvector"}:
        raise ValueError("Unsupported qwen_mode")
    model, dtype = _load(torch, device)
    cache = OrderedDict()

    def prompt(path: Path, transcript: str | None):
        ref = _reference(path)
        key = (pcm_sha(ref), transcript)
        if key not in cache:
            item = model.create_voice_clone_prompt(
                ref_audio=(ref, _NATIVE_RATE),
                ref_text=transcript,
                x_vector_only_mode=transcript is None,
            )[0]
            cache[key] = item
            if len(cache) > 8:
                cache.popitem(last=False)
        cache.move_to_end(key)
        return cache[key], key[0]

    def call(task):
        target = task["target"]
        if target not in LANGUAGES:
            raise ValueError("Unsupported target language")
        speech_s = float(task["speech_s"])
        params = _params(speech_s)
        spoken = tts_text(task["text"], target)
        seed = int(task["seed"])
        output = Path(task["output"])
        if any(
            output.resolve() == Path(task[k]).resolve()
            for k in ("prompt_audio", "reference")
            if task.get(k)
        ):
            raise ValueError("Refusing to overwrite a source recording")

        source_hash = speaker_hash = None
        with torch.inference_mode():
            if mode != "xvector":
                text = (task.get("prompt_text") or "").strip()
                if not text:
                    raise ValueError("ICL requires a source transcript")
                item, source_hash = prompt(Path(task["prompt_audio"]), text)
                speaker_hash = source_hash
            if mode != "icl":
                voice, speaker_hash = prompt(Path(task["reference"]), None)
                item = (
                    voice
                    if mode == "xvector"
                    else replace(item, ref_spk_embedding=voice.ref_spk_embedding)
                )
            # A cache hit must not change the sampling stream of this take.
            random.seed(seed)
            np.random.seed(seed % (2**32))
            torch.manual_seed(seed)
            waves, rate = model.generate_voice_clone(
                text=spoken, language=LANGUAGES[target], voice_clone_prompt=[item], **params
            )
        if len(waves) != 1 or rate != _NATIVE_RATE:
            raise ValueError("Unexpected Qwen batch size or native sample rate")
        native = np.asarray(waves[0], dtype="f")
        if (
            native.ndim != 1
            or len(native) < rate * 0.055
            or not np.isfinite(native).all()
            or np.max(np.abs(native)) < 1e-6
        ):
            raise ValueError("Unusable Qwen synthesis")
        wave = signal.resample_poly(native, SR // rate, 1).astype("f")
        features = analyze_prosody(wave, SR)
        quality = {
            "sample_peak": float(np.max(np.abs(wave))),
            "overload_samples": int(np.count_nonzero(np.abs(wave) > 1)),
            "rms_dbfs": 10 * math.log10(float(np.mean(wave.astype("f8") ** 2))),
            "duration_ratio": len(wave) / SR / speech_s,
            "active_s": features["active_s"],
            "whisper_probability": features["whisper_probability"],
            "voiced_ratio": features["voiced_ratio"],
        }
        save_audio(output, wave)
        return dict(
            model=MODEL_NAME,
            strategy=mode,
            spoken=spoken,
            seed=seed,
            dtype=dtype,
            params=params,
            prompt_pcm_sha256=source_hash,
            speaker_pcm_sha256=speaker_hash,
            native_rate=rate,
            sample_rate=SR,
            seconds=len(wave) / SR,
            pcm_sha256=pcm_sha(wave),
            max_tokens=params["max_new_tokens"],
            likely_truncated=len(native) >= (params["max_new_tokens"] - 1) * _CODEC_HOP,
            quality=quality,
        )

    return call
