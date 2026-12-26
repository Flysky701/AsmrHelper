"""Compare two alignments of complete, unmodified cue windows.

The decoded background is never changed here. Whole dry candidates are fitted
exactly as in the renderer. Only their word boundaries and diagnostics leave
this worker. A failed measurement must stay distinguishable from a clean one.
"""

from __future__ import annotations
from pathlib import Path

import numpy as np
from scipy.signal import resample_poly

from .common import ALIGN, LANGUAGES, SR, sha, sound
from .fit import fit_candidate, trim_synthetic_padding


def fitted_audio(row, frames):
    path = Path(row["path"])
    if sha(path) != row["file_sha256"]:
        raise ValueError("Dry audio changed")
    dry, meta = trim_synthetic_padding(sound(path, mono=True), SR, frames, detect_padding=True)
    if meta != row["trim"]:
        raise ValueError("Different padding during alignment")
    audio, _ = fit_candidate(dry, SR, frames)
    start = row["cadence"]["offset"]
    end = start + len(audio)
    if start < 0 or end > frames:
        raise ValueError("Dry audio outside edit window")
    y = np.zeros(frames, dtype="float32")
    y[start:end] = audio
    return y


def _views(model, entries):
    """Return two word-boundary views per clip with padding removed in seconds."""
    calls = []
    for key, x, text, language in entries:
        mono = x.mean(axis=1) if x.ndim == 2 else x
        y = resample_poly(mono, 1, 3)
        y = y * (0.8 / max(1e-6, float(np.max(abs(y)))))
        for lead in (180, 360):
            values = np.pad(y, (lead * 16, 240 * 16))
            calls.append((key, text, LANGUAGES[language], (values, 16000), lead / 1000))
    views = {}
    errors = {}

    def batch(chunk):
        try:
            aligned = model.align(
                audio=[k[3] for k in chunk],
                text=[k[1] for k in chunk],
                language=[k[2] for k in chunk],
            )
            if len(aligned) != len(chunk):
                raise ValueError("Different count of aligned utterances")
            parsed = [
                [
                    dict(
                        text=w.text,
                        start=round(w.start_time - pad, 4),
                        end=round(w.end_time - pad, 4),
                    )
                    for w in value.items
                ]
                for (_, _, _, _, pad), value in zip(chunk, aligned, strict=True)
            ]
        except (ValueError, RuntimeError, TypeError, IndexError, AttributeError, KeyError) as exc:
            if len(chunk) == 1:
                errors[chunk[0][0]] = type(exc).__name__ + ": " + str(exc)[:180]
                return
            mid = len(chunk) // 2
            batch(chunk[:mid])
            batch(chunk[mid:])
            return
        for call, words in zip(chunk, parsed, strict=True):
            views.setdefault(call[0], []).append(words)

    for i in range(0, len(calls), 4):
        batch(calls[i : i + 4])
    return views, errors


def _measure(model, task, assessor):
    guide = Path(task["guide"])
    if sha(guide) != task["guide_sha256"]:
        raise ValueError("Source guide changed")
    src = sound(guide)
    result = {}
    for cue in task["cues"]:
        lo, hi = cue["start_frame"], cue["end_frame"]
        if not 0 <= lo < hi <= len(src):
            raise ValueError("Guide window out of range")
        clips = [("original", src[lo:hi], cue["source"], task["language"])]
        for row in cue["candidates"]:
            try:
                y = fitted_audio(row, hi - lo)
                clips.append((row["id"], y, row["text"], task["target"]))
            except (OSError, RuntimeError, ValueError) as exc:
                result[row["id"]] = dict(flag=None, reason="fit_failed", error=str(exc)[:180])
        views, errors = _views(model, clips)
        for key, y, _, _ in clips[1:]:
            err = errors.get("original") or errors.get(key)
            if err or len(views.get(key, ())) != 2 or len(views.get("original", ())) != 2:
                result[key] = dict(flag=None, reason="aligner_failed", error=err)
                continue
            try:
                info = assessor(
                    y, views[key], views["original"], SR, source_duration_s=(hi - lo) / SR
                )
            except (TypeError, ValueError, IndexError, RuntimeError) as exc:
                info = dict(flag=None, reason="analysis_failed", error=str(exc)[:180])
            result[key] = dict(**info, target_views=views[key], source_views=views["original"])
    return dict(measurements=result)


def evaluator(torch, device, config):
    from qwen_asr import Qwen3ForcedAligner
    from .lead_in import assess_lead_in

    model = Qwen3ForcedAligner.from_pretrained(
        str(ALIGN),
        device_map="cuda:0" if device == "cuda" else "cpu",
        dtype=torch.bfloat16 if device == "cuda" else torch.float32,
        attn_implementation="sdpa",
        local_files_only=True,
    )
    return lambda task: _measure(model, task, assess_lead_in)


def plan(clips, target):
    """Analyze eligible takes only. Group into clips for reliable checkpoints."""
    for clip in clips:
        windows = []
        for q in clip["cues"]:
            if q["status"] != "speech":
                continue
            rows = [
                {k: t[k] for k in ("id", "text", "path", "file_sha256", "trim", "cadence")}
                for t in q["candidates"]
                if t.get("accepted")
            ]
            if rows:
                windows.append(
                    dict(
                        key=q["key"],
                        source=q["line"].get("source") or q["source_text"],
                        start_frame=round(q["start"] * SR),
                        end_frame=round(q["end"] * SR),
                        candidates=rows,
                    )
                )
        if windows:
            yield dict(
                key=clip["id"],
                guide=clip["guide"],
                guide_sha256=sha(Path(clip["guide"])),
                language=clip["language"],
                target=target,
                cues=windows,
            )


def attach(clips, jobs):
    tasks = list(plan(clips, jobs.config["target"]))
    result = jobs.run("onsets", "onsets", tasks)
    for clip in clips:
        item = result.get(clip["id"])
        if not item:
            continue
        clip["seconds"] += item["seconds"]
        if item["status"] != "ok":
            clip["failures"]["onsets"] = item["result"]
            clip["reasons"].append("onset_measurement_failed")
        observations = item["result"].get("measurements", {})
        for q in clip["cues"]:
            for t in q.get("candidates", []):
                if t.get("accepted"):
                    t["lead_in"] = observations.get(t["id"], dict(flag=None, reason="unavailable"))
