"""Build transcript-matched local prompts for short OmniVoice utterances.

The prompt is a private, disposable model input. Only complete utterances from
one prepared clip are eligible. Direction and pitch are conservative guards,
not speaker verification. An ambiguous or isolated cue retains its own prompt.
"""
from __future__ import annotations

from collections import Counter
from itertools import combinations
import math
from pathlib import Path
import re
import unicodedata

import numpy as np

from .common import SR, pcm_sha, save_audio, sha, sound

_HOP = SR // 25  # OmniVoice drops a partial codec frame at the prompt's end.
_GAP = round(SR * 0.10)
_MAX_DISTANCE_S = 12.0
_GOAL_S = 4.0
_MAX_S = 8.0


def _direction(cue: dict) -> str | None:
    value = cue.get("ild_db")
    if value is None and cue.get("refs"):
        value = cue["refs"][0].get("meta", {}).get("ild_db")
    if value is None or not math.isfinite(value):
        return None
    return "L" if value >= 2.0 else "R" if value <= -2.0 else "C"


def _same_voice(a: dict, b: dict) -> bool:
    for field in ("speaker_id", "speaker", "language"):
        if a.get(field) != b.get(field):
            return False
    if not _direction(a) or _direction(a) != _direction(b):
        return False
    x, y = a["prosody"], b["prosody"]
    # Vowels and unvoiced consonants can differ markedly within one sentence.
    # Compare pitch only if both sides have sustained, reliable voicing.
    if all(p["voiced_ratio"] > .42 and p["pitch_confidence"] > .65
           and p["active_s"] > .30 and p["f0_hz"] > 0 for p in (x, y)):
        if abs(12 * math.log2(x["f0_hz"] / y["f0_hz"])) > 8:
            return False
    if (abs(x["whisper_probability"] - y["whisper_probability"]) > .60
            and abs(x["voiced_ratio"] - y["voiced_ratio"]) > .60):
        return False
    return True


def _words(cue):
    text = unicodedata.normalize("NFKC", cue.get("source_text") or "").casefold()
    return "".join(c for c in text if c.isalnum())


def _reject(anchor, other):
    if other.get("status") != "speech" or not other.get("prompt_audio"):
        return "not_speech"
    if not _words(other) or re.search(r"[\[\]{}<>]", other["source_text"]):
        return "missing_words"
    if _words(anchor) == _words(other):
        return "repetition"
    if other["speech_start"] < anchor["speech_end"] and anchor["speech_start"] < other["speech_end"]:
        return "overlap"
    if max(anchor["speech_start"] - other["speech_end"],
           other["speech_start"] - anchor["speech_end"]) > _MAX_DISTANCE_S:
        return "distance"
    if not other.get("prosody") or other["prosody"]["active_s"] < .25:
        return "little_speech"
    word = other.get("word_confidence") or 0
    evidence = (other.get("evidence") or {}).get("confidence") or 0
    if not (word >= .60 or evidence >= .80):
        return "uncertain_asr"
    if _direction(other) != _direction(anchor):
        return "direction"
    if not _same_voice(anchor, other):
        return "speaker_or_delivery"
    return None


def _cost(anchor, other):
    x, y = anchor["prosody"], other["prosody"]
    difference = abs(x["whisper_probability"] - y["whisper_probability"])
    voicing = abs(x["voiced_ratio"] - y["voiced_ratio"])
    gap = max(0.0, anchor["speech_start"] - other["speech_end"],
              other["speech_start"] - anchor["speech_end"])
    confidence = max(other.get("word_confidence") or 0, (other.get("evidence") or {}).get("confidence") or 0)
    return .40 * difference + .25 * voicing + gap / 24 + .25 * max(0.0, 1.0 - confidence)


def _frames(cue):
    return round(cue["speech_end"] * SR) - round(cue["speech_start"] * SR)


def _pick(anchor: dict, cues: list[dict]):
    if not _direction(anchor) or not anchor.get("prosody") or not _words(anchor):
        return [], {"unknown_anchor": 1}
    if _frames(anchor) >= _GOAL_S * SR:
        return [], {"sufficient_length": 1}
    rejected = Counter()
    candidates = []
    for other in cues:
        if other["key"] == anchor["key"]:
            continue
        reason = _reject(anchor, other)
        if reason:
            rejected[reason] += 1
        else:
            candidates.append((_cost(anchor, other), other))
    candidates.sort(key=lambda item: (item[0], item[1]["speech_start"], item[1]["key"]))
    # Prefer enough speech to condition on without drowning the target's style
    # in many spliced examples. Cap search per cue, including on a long track.
    best_score = math.inf
    best = []
    for count in range(1, 4):
        for group in combinations(candidates[:8], count):
            others = sorted((c for _, c in group), key=lambda c: c["speech_start"])
            total = _frames(anchor) + sum(_frames(c) + _GAP for c in others)
            if math.ceil(total / _HOP) * _HOP > _MAX_S * SR:
                continue
            if len({_words(c) for c in others}) != count:
                continue
            if any(a["speech_end"] > b["speech_start"] or not _same_voice(a, b)
                   for a, b in combinations(others, 2)):
                continue
            score = (max(0., _GOAL_S - total / SR) + .18 * max(0., total / SR - _GOAL_S)
                     + sum(cost for cost, _ in group) / count + .16 * (count - 1))
            if score < best_score:
                best_score, best = score, others
    if candidates and not best:
        rejected["duration_budget"] += 1
    return best, dict(rejected)


def _compose(parts, root):
    """Keep the target last. Insert pauses only in this conditioning signal."""
    extra = -(sum(_frames(c) for c in parts) + _GAP * (len(parts) - 1)) % _HOP
    offset, segments, data = 0, [], []
    for i, cue in enumerate(parts):
        path = Path(cue["prompt_audio"])
        x = sound(path, mono=True)
        if len(x) != _frames(cue) or len(x) < _HOP or np.max(np.abs(x)) < 1e-7:
            raise ValueError(f"Unaligned or silent utterance prompt: {cue['key']}")
        if i:
            gap = _GAP + (extra if i == 1 else 0)
            data.append(np.zeros(gap, dtype="f"))
            offset += gap
        # Internal joins only. Leave external boundaries at their original time.
        fade = np.linspace(0., 1., round(.003 * SR), dtype="f")
        if i:
            x[:len(fade)] *= fade
        if i + 1 < len(parts):
            x[-len(fade):] *= fade[::-1]
        data.append(x)
        segments.append(dict(cue=cue["key"], text=cue["source_text"].strip(),
                             start_frame=offset, end_frame=offset + len(x),
                             file_sha256=sha(path)))
        offset += len(x)
    result = np.concatenate(data)
    path = root / "ctx" / (pcm_sha(result)[:24] + ".wav")
    if any(path.resolve() == Path(c["prompt_audio"]).resolve() for c in parts):
        raise ValueError("Refusing to replace a source prompt")
    if not path.exists():
        save_audio(path, result)
    elif not np.array_equal(sound(path, mono=True), result):
        raise ValueError("Cached context prompt changed")
    return str(path), " ".join(s["text"] for s in segments), segments


def contextualize(clips, tasks, root: Path) -> list[dict]:
    """Return new task dicts; preserve the target text, time, seed and output.

    Input clips are the result of takes.prepare. Matching uses cue keys within
    the same clip. No sound or untranscribed gaps from a broad reference WAV
    are copied into the prompt. Caller chooses a separate experiment output.
    """
    lookup = {}
    for clip in clips:
        for cue in clip["cues"]:
            key = (clip["id"], cue["key"])
            if key in lookup:
                raise ValueError("Duplicate context cue key")
            lookup[key] = (clip, cue)
    out, cache = [], {}
    for task in tasks:
        key = (task["clip"], task["cue"])
        if key not in lookup:
            raise ValueError("Missing context cue")
        clip, anchor = lookup[key]
        if (anchor.get("status") != "speech"
                or Path(task["prompt_audio"]).resolve() != Path(anchor["prompt_audio"]).resolve()
                or task["prompt_text"].strip() != anchor["source_text"].strip()
                or not task["prompt_text"].strip()):
            raise ValueError("Source prompt/transcript does not match its prepared cue")
        if key not in cache:
            others, rejected = _pick(anchor, clip["cues"])
            context = dict(anchor=anchor["key"], direction=_direction(anchor),
                           expanded=bool(others), rejected=rejected)
            update = {"context": context}
            if others:
                audio, text, segments = _compose(others + [anchor], Path(root))
                context.update(segments=segments, seconds=segments[-1]["end_frame"] / SR,
                               file_sha256=sha(Path(audio)))
                update.update(prompt_audio=audio, prompt_text=text)
            cache[key] = update
        out.append(dict(task, **cache[key]))
    return out
