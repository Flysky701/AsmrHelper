"""Rank whole, trimmed speech takes before any time scaling or spatial mixing.

The transcript comparison is conservative. A mismatch may be an ASR error and
should trigger another attempt or review. Prosody, short-delay correlation and
narrow tones are acoustic proxies, not identity or perceptual quality scores.
The weights and review limits below are shared across languages and recordings.
"""

from __future__ import annotations

import math
import unicodedata
from functools import lru_cache

import numpy as np

from .prosody import compare_prosody
from .quality import quality_report


@lru_cache(maxsize=1)
def _simplifier():
    from opencc import OpenCC

    return OpenCC("t2s")


def _normalize(text: str, lang: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    language = lang.strip().lower().replace("_", "-").split("-", 1)[0]
    if language in {"zh", "cmn", "chinese"}:
        text = _simplifier().convert(text)
    # Preserve accents, Japanese long vowels and Chinese homophones. A decimal
    # point, sign or percent suffix can change a number even when words match.
    decimal = "," if language in {"de", "it", "fr", "es", "pt", "ru"} else "."
    units = []
    for i, c in enumerate(text):
        category = unicodedata.category(c)[0]
        before = text[i - 1] if i else ""
        after = text[i + 1 : i + 2]
        if category in "LN" or (category == "M" and units and c not in "\ufe0e\ufe0f"):
            units.append(c)
        elif c == decimal and before.isdecimal() and after.isdecimal():
            units.append(".")
        elif c in "+-−" and after.isdecimal() and not before.isdecimal():
            units.append("+" if c == "+" else "-")
        elif c in "%‰" and before.isdecimal():
            units.append(c)
    return "".join(units)


def _edits(a: str, b: str) -> int:
    """Levenshtein distance using one row per step and O(min(m, n)) memory."""
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    if not b:
        return len(a)
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        new = [i]
        for j, y in enumerate(b, 1):
            new.append(min(new[-1] + 1, row[j] + 1, row[j - 1] + (x != y)))
        row = new
    return row[-1]


def _screen(audio: np.ndarray, sr: int) -> dict:
    # The caller provides only the isolated new take. Duplicate it across ears
    # and compare against silence so quality_report screens the full waveform.
    # This cannot detect changes to the original bed or localize their cause.
    stereo = np.broadcast_to(audio[:, None], (len(audio), 2))
    report = quality_report(np.zeros_like(stereo), stereo, sr, [(0.0, len(audio) / sr)])
    grain = report["grain"]["output"]
    tone = grain["stationary_tone"]
    coverage = grain["risk_frames"] / max(1, grain["analysis_frames"])
    tone_coverage = min(1.0, tone["seconds"] * sr / len(audio)) if tone else 0.0
    return {
        "warnings": report["warnings"],
        "errors": report["errors"],
        "sample_peak": report["sample_peak"],
        "true_peak_dbtp": report["true_peak_dbtp"],
        "overload_samples": report["overload_samples"] // 2,
        "flat_rail_centers": report["flat_rail_centers"] // 2,
        "grain": grain,
        "grain_coverage": coverage,
        "tone_coverage": tone_coverage,
    }


def evaluate(
    source: dict,
    candidate: dict,
    *,
    expected: str,
    heard: str,
    lang: str,
    audio: np.ndarray,
    sr: int,
    slot_s: float,
    speech_s: float,
) -> dict:
    """Score a mono float take against two analyze_prosody descriptors.

    Higher ranks first. Accepted takes always outrank rejected ones. Retry is
    false for unusable targets, missing source speech or invalid time windows.
    CER divides by the normalized reference length (minimum one), so insertions
    can produce CER > 1. Only the bounded rank combines the four components.
    """
    audio = np.asarray(audio)
    if audio.ndim != 1 or audio.dtype.kind != "f":
        raise ValueError("audio must be a one-dimensional floating point waveform")
    if not isinstance(sr, (int, np.integer)) or isinstance(sr, bool) or sr < 2000:
        raise ValueError("expected an integer sample rate of at least 2000 Hz")
    sr = int(sr)
    target = _normalize(expected, lang)
    observed = _normalize(heard, lang)
    edits = _edits(target, observed)
    cer = edits / max(1, len(target))
    duration = len(audio) / sr
    reasons: list[str] = []
    result = {
        "score": 0.0,
        "accepted": False,
        "retry": False,
        "reasons": reasons,
        "cer": cer,
        "edits": edits,
        "target_chars": len(target),
        "heard_chars": len(observed),
        "duration_s": duration,
        "prosody_distance": 1.0,
        "prosody_components": {},
        "quality": None,
    }
    if not target:
        reasons.append("empty_target")
    if not all(math.isfinite(t) and t > 0 for t in (slot_s, speech_s)):
        reasons.append("invalid_window")
    if not source["active_s"]:
        reasons.append("silent_source")
    if reasons:
        return result

    if edits:
        reasons.append("transcript_mismatch" if observed else "missing_transcript")
    # Keep the 5% limit inclusive, allowing only roundoff at a sample boundary.
    if len(audio) > float(slot_s) * sr * 1.05 + 1e-8:
        reasons.append("overlong")
    result["retry"] = True
    if not len(audio):
        reasons.append("empty_audio")
        return result
    if not np.isfinite(audio).all():
        reasons.append("nonfinite_samples")
        return result
    if not candidate["active_s"] or not np.any(audio != audio[0]):
        reasons.append("silent_audio")
        return result

    comparison = compare_prosody(source, candidate)
    distance = comparison["distance"]
    quality = _screen(audio, sr)
    reasons.extend(quality["errors"])
    if quality["flat_rail_centers"]:
        reasons.append("flat_rail")
    grain = quality["grain"]
    # Require sustained evidence across *all* frames. A few isolated voiced
    # peaks or a handful of eligible fricative frames must not veto a take.
    grain_fraction = quality["grain_coverage"]
    tone_fraction = quality["tone_coverage"]
    if grain["risk_frames"] >= 5 and grain_fraction >= 0.25:
        reasons.append("repeated_grains")
    if tone_fraction >= 0.5:
        reasons.append("stationary_tone")
    if distance >= 0.55:
        reasons.append("prosody_mismatch")

    speech_ratio = duration / float(speech_s)
    slot_ratio = duration / float(slot_s)
    tempo_change = abs(math.log2(speech_ratio))
    if tempo_change > 1.0:
        reasons.append("duration_mismatch")
    # Reserve most of the fit term for the original cadence. Penalize using
    # up the last 5% of permitted overshoot even when the take fits the cap.
    fit = max(0.0, 1.0 - 0.8 * tempo_change - 0.2 * min(1.0, max(0.0, slot_ratio - 1) / 0.05))
    risk = min(1.0, 4.0 * grain_fraction + 2.0 * tone_fraction)
    if quality["errors"] or quality["flat_rail_centers"]:
        risk = 1.0
    elif "intersample_overload" in quality["warnings"]:
        risk = min(1.0, risk + 0.25)

    text = 1.0 / (1.0 + 4.0 * cer)
    acoustic = 1.0 - distance
    clean = 1.0 - risk
    rank = 0.50 * text + 0.25 * acoustic + 0.15 * fit + 0.10 * clean
    result.update(
        score=rank * 0.49 if reasons else rank,
        accepted=not reasons,
        retry=bool(reasons),
        slot_ratio=slot_ratio,
        speech_ratio=speech_ratio,
        prosody_distance=distance,
        prosody_components=comparison["components"],
        quality=quality,
        components={"text": text, "prosody": acoustic, "duration": fit, "cleanliness": clean},
    )
    return result
