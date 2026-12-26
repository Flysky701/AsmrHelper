"""Choose whole takes jointly, for compatible nearby turns of one inferred voice.

Keep each source turn's own delivery as the baseline. In particular a voiced
source followed by a whisper should retain that change. The sequence cost
applies only to the *additional* shift in pitch, voicing, breath and spectrum
introduced by replacement. No pitch, time or sample manipulation takes place.
"""

from __future__ import annotations

import math
import numpy as np

from .primer import groups


def _pitch_support(p):
    if p["f0_hz"] <= 0 or p["voiced_s"] < 0.12:
        return 0.0
    return min(1.0, p["voiced_ratio"] / 0.46) * min(1.0, p["pitch_confidence"] / 0.75)


def profile(source, take):
    """A small signed vector. Values near zero indicate a close delivery."""
    p = take["prosody"]
    pitched = min(_pitch_support(source), _pitch_support(p))
    semitones = 12 * math.log2(p["f0_hz"] / source["f0_hz"]) if pitched else 0.0
    # Aggregate bands are less sensitive to a single vowel or sibilant.
    s = np.maximum(-48.0, np.asarray(source["band_levels_db"], dtype=float))
    t = np.maximum(-48.0, np.asarray(p["band_levels_db"], dtype=float))
    levels = t - s
    body = float(np.median(levels[1:4]))
    air = float(np.median(levels[4:7]))
    z = np.array(
        [
            semitones / 4.0,
            (p["voiced_ratio"] - source["voiced_ratio"]) / 0.38,
            (p["breathiness"] - source["breathiness"]) / 0.32,
            (air - body) / 9.0,
            (p["spectral_tilt_db"] - source["spectral_tilt_db"]) / 11.0,
            (p["hnr_db"] - source["hnr_db"]) / 12.0,
        ]
    )
    if not np.isfinite(z).all():
        raise ValueError("Nonfinite delivery comparison")
    return z, pitched


def _deviation(z, pitch):
    weights = np.array([0.28 * pitch, 0.23, 0.12, 0.15, 0.13, 0.09])
    # Ignore differences near the measurement floor. Saturate large differences.
    return float(np.clip((abs(z) - 0.10) / 1.4, 0.0, 1.0) @ weights / weights.sum())


def _candidate(cue, t):
    z, w = profile(cue["prosody"], t)
    difference = _deviation(z, w)
    alert = (t.get("lead_in") or {}).get("flag") is True
    p = t["prosody"]
    # Mark severe changes as review risks even when no alternatives exist.
    q = cue["prosody"]
    changed_type = (
        abs(p["voiced_ratio"] - q["voiced_ratio"]) > 0.48
        and abs(p["whisper_probability"] - q["whisper_probability"]) > 0.36
    )
    high_pitch = w > 0.7 and abs(z[0]) > 1.55
    grain = (t.get("quality") or {}).get("grain_coverage", 0.0)
    local = 0.17 * difference + 0.085 * min(1.0, 5 * grain) + 0.185 * alert + 0.115 * changed_type
    return dict(
        take=t,
        features=(z, w),
        value=t["score"] - local,
        local=local,
        deviation=difference,
        alerts=[
            k
            for k, b in (
                ("voicing_shift", changed_type),
                ("pitch_shift", high_pitch),
                ("added_lead_in", alert),
            )
            if b
        ],
    )


def transition(a, b, gap):
    za, wa = a["features"]
    zb, wb = b["features"]
    # Avoid penalizing changes in F0 visibility at voiced/whisper transitions.
    shift = _deviation(zb - za, min(wa, wb))
    return 0.135 * shift * min(1.0, max(0.0, (8.0 - gap) / 5.0))


def optimize(cues):
    """Dynamic programming over eligible candidates only, ties by generation order."""
    kept = []
    nodes = []
    for q in cues:
        good = [t for t in q["candidates"] if t["accepted"]]
        if not good:
            continue
        kept.append(q)
        nodes.append([_candidate(q, t) for t in sorted(good, key=lambda t: (t["index"], t["id"]))])
    if not nodes:
        return []
    values = [n["value"] for n in nodes[0]]
    back = []
    for i in range(1, len(nodes)):
        links = []
        new = []
        gap = max(0.0, kept[i]["speech_start"] - kept[i - 1]["speech_end"])
        for n in nodes[i]:
            profits = [
                v - transition(prev, n, gap) for prev, v in zip(nodes[i - 1], values, strict=True)
            ]
            parent = max(range(len(profits)), key=profits.__getitem__)
            new.append(n["value"] + profits[parent])
            links.append(parent)
        values = new
        back.append(links)
    path = [max(range(len(values)), key=values.__getitem__)]
    for links in reversed(back):
        path.append(links[path[-1]])
    picks = []
    prev = None
    for i, k in enumerate(reversed(path)):
        n = nodes[i][k]
        t = n["take"]
        solo = max(nodes[i], key=lambda node: node["take"]["score"])["take"]
        cost = (
            0.0
            if not i
            else transition(prev, n, max(0.0, kept[i]["speech_start"] - kept[i - 1]["speech_end"]))
        )
        picks.append(
            (
                kept[i],
                dict(
                    chosen=t["id"],
                    independent=solo["id"],
                    score=t["score"],
                    local_cost=n["local"],
                    deviation=n["deviation"],
                    transition_cost=cost,
                    alerts=n["alerts"],
                ),
            )
        )
        prev = n
    return picks


def attach(clip):
    for _, cues in groups([clip]):
        for q, result in optimize(cues):
            q["sequence"] = dict(result, members=[c["key"] for c in cues])
