"""Use only previously verified dry Mandarin takes within one compatible local voice.
The prompt is never part of the deliverable. A cue with no eligible candidate
keeps its source as the sole reference. Do not cross clips or known speakers.
"""

from __future__ import annotations
from pathlib import Path

import numpy as np
import soundfile as sf

from .common import SR, pcm_sha, sha, save_audio, sound
from .context_reference import _same_voice, _words
from .fit import trim_synthetic_padding
from .generate import tts_text


def groups(clips):
    for clip in clips:
        units = []
        for row in clip["cues"]:
            if row.get("status") != "speech" or not row.get("prompt_audio") or not _words(row):
                continue
            eligible = []
            for i, g in enumerate(units):
                if row["speech_start"] - g[0]["speech_start"] > 21:
                    continue
                if any(not _same_voice(row, p) for p in g):
                    continue
                eligible.append(i)
            if eligible:
                units[eligible[-1]].append(row)
            else:
                units.append([row])
        for g in units:
            yield clip["id"], g


def prepared(x):
    amp = float(np.max(np.abs(x)))
    if amp < 1e-7:
        raise ValueError("unusable primer")
    x = x * (0.75 / amp)
    # No changes to the reference or recording, only the model input.
    window = np.sin(np.linspace(0, np.pi / 2, round(0.003 * SR))) ** 2
    x[: len(window)] *= window
    x[-len(window) :] *= window[::-1]
    return x.astype("f")


def valid_take(take):
    if take.get("strategy") not in ("plain", "compact", "natural", "direct"):
        return False
    if not take.get("trim") or take.get("cer") != 0 or take.get("trim", {}).get("silent"):
        return False
    if not set(take["reasons"]) <= {
        "duration_mismatch",
        "activity_mismatch",
        "overlong",
        "late_or_short_body",
    }:
        return False
    f = take.get("prosody")
    return bool(f and 0.3 <= f["active_s"] <= 6.0 and f["duration_s"] <= 7.0)


def _rank(cue, owner, take):
    f = take["prosody"]
    delivery = abs(f["whisper_probability"] - cue["prosody"]["whisper_probability"])
    cost = 0.75 * take["prosody_distance"] + 0.12 * delivery
    cost += 0.21 * max(0.0, min(1.0, (2.4 - f["active_s"]) / 2.4))
    cost += 0.25 * max(0.0, 0.80 - f["active_ratio"])
    cost += 0.03 * (take["strategy"] == "compact")
    if not (take.get("accepted") or take["reasons"] == ["overlong"]):
        cost += 0.18
    if owner["key"] == cue["key"]:
        cost += 0.07
    return cost, take["id"]


def _export(cue, owner, take, root, join):
    path = Path(take["path"])
    hashed = sha(path)
    if hashed != take.get("file_sha256"):
        raise ValueError("Dry primer changed after verification")
    clean, meta = trim_synthetic_padding(
        sound(path, mono=True), SR, owner["slot_frames"], detect_padding="landmarks" in owner
    )
    if take["trim"] != meta:
        raise ValueError("Different trim information")
    wave = prepared(clean)
    text = tts_text(take["text"], "zh")
    if join:
        original = prepared(sound(Path(cue["prompt_audio"]), mono=True))
        lead = (cue["line"].get("source") or cue["source_text"]).rstrip()
        if lead[-1] not in "，。？！、….!?,":
            lead += "。" if not lead[-1].isascii() else "."
        text = lead + " " + text
        wave = np.concatenate((original, np.zeros(round(0.12 * SR), dtype="f"), wave))
    pad = (-len(wave)) % (SR // 25)
    if pad:
        wave = np.pad(wave, (0, pad))
    path = root / "primers" / (pcm_sha(wave) + ".wav")
    if not path.exists():
        save_audio(path, wave)
    # Averaging a single channel can turn a negative zero into positive zero.
    # Verify the actual stored samples before any downmix or resampling.
    if path.is_symlink():
        raise ValueError("Unsafe primer path")
    stored, rate = sf.read(path, dtype="float32")
    if rate != SR or stored.ndim != 1 or pcm_sha(stored) != pcm_sha(wave):
        raise ValueError("Changed primer")
    return dict(
        prompt_text=text,
        prompt_audio=str(path),
        sha=sha(path),
        primer=dict(
            source=take["id"],
            source_sha=hashed,
            pcm=pcm_sha(wave),
            rank=_rank(cue, owner, take)[0],
            same=cue["key"] == owner["key"],
            duration=len(wave) / SR,
        ),
    )


def attach(clips, requests, root):
    """Decorate retry requests in place. Return a reason for any fallback."""
    want = {}
    for req in requests:
        if req["strategy"] in {"omni_zh", "omni_join", "omni_dual"}:
            want.setdefault((req["clip"], req["cue"]), []).append(req)
    if not want:
        return
    for clip, group in groups(clips):
        pool = [(q, t) for q in group for t in q.get("candidates", []) if valid_take(t)]
        if not pool:
            continue
        for cue in group:
            for req in want.pop((clip, cue["key"]), []):
                dual = req["strategy"] == "omni_dual"
                own = [v for v in pool if v[0]["key"] == cue["key"]]
                choices = (own or pool) if dual else pool
                owner, take = min(choices, key=lambda pair: _rank(cue, *pair))
                try:
                    ref = _export(cue, owner, take, root, req["strategy"] == "omni_join")
                except (ValueError, OSError) as exc:
                    _fallback(req, str(exc))
                    continue
                if dual:
                    req.update(second=ref, mix=[0.55] * 8)
                else:
                    req.update(
                        prompt_text=ref["prompt_text"],
                        prompt_audio=ref["prompt_audio"],
                        prompt_sha256=ref["sha"],
                        primer=ref["primer"],
                    )
    for remaining in want.values():
        for req in remaining:
            _fallback(req, "No verified Mandarin primer")


def _fallback(req, reason):
    req.update(planned_strategy=req["strategy"], strategy="omni_icl", fallback=reason)
