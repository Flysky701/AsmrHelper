"""Conservative pre-selection for English ASR alternatives. Operate only on complete observed readings."""

import re
from pathlib import Path
import numpy as np

from .analysis_audio import asr_audio, highpass, link
from .common import SR, sha, sound
from . import whisper

from statistics import median


def spoken_form(v):
    x = re.sub(r"[^A-Za-z0-9' -]", "", v.replace("’", "'")).lower().strip()
    return " " + x[:1].upper() + x[1:] + "."


def adjust(choices, views):
    if len(choices["options"]) < 2:
        return choices
    if len(views) != 3:
        raise ValueError("Three audio views required")
    canonical = [spoken_form(t) for t in choices["options"]]
    if len(set(canonical)) != len(canonical) or any(not k.strip(" .") for k in canonical):
        return choices
    if any(not all(k in v and np.isfinite(v[k]) for k in canonical) for v in views):
        return choices
    options = choices["options"]
    support = choices["support"]

    def evidence(i):
        return [e[spoken_form(options[i])] for e in views]

    order = sorted(range(len(options)), key=lambda i: -median(evidence(i)))
    first = order[0]
    margins = [
        float(e[spoken_form(options[first])] - max(e[spoken_form(options[i])] for i in order[1:]))
        for e in views
    ]
    win = options[first]

    def words(a):
        return re.findall(r"[a-z0-9]+(?:['’][a-z]+)?", a.lower())

    base = words(choices["text"])
    alt = words(win)
    drop = len(alt) < len(base) and set(alt) <= set(base)
    grow = len(alt) > max(3, len(base) * 2.0) or len(alt) > max(5.0, choices["speech_s"] * 6.5)
    supported = support[first] >= max(support) or (
        support[first] == 0 and min(margins) > 0.45 and len(alt) == len(base)
    )
    confident = min(margins) > 0.3 and median(margins) > 0.46
    result = dict(
        choices,
        acoustic=dict(leader=first, margins=margins, drop=drop, grow=grow, supported=supported),
    )
    if confident and supported and not drop and not grow:
        result.update(
            text=win, options=[win], support=[support[first]], discarded_options=list(options)
        )
    return result


def _scores(model, tokenizer, x, options):
    from faster_whisper.audio import pad_or_trim

    y = np.pad(asr_audio(x), (3200, 3200))
    if len(y) >= 30 * 16000:
        raise ValueError("Score short utterances individually")
    encoded = model.encode(pad_or_trim(model.feature_extractor(y)))
    scores = {}
    for t in options:
        text = spoken_form(t)
        ids = tokenizer.encode(text)
        if not 1 <= len(ids) <= 285:
            raise ValueError("Alternative exceeds decoder budget")
        aligned = model.model.align(encoded, tokenizer.sot_sequence, [ids], max(1, len(y) // 160))[
            0
        ]
        p = np.asarray(aligned.text_token_probs)
        if len(p) != len(ids) or not np.isfinite(p).all():
            raise ValueError("Incomplete token scores")
        scores[text] = float(np.log(np.maximum(p, 1e-7)).sum() / len(ids) ** 0.72)
    return scores


def ranker(torch, device, config):
    from faster_whisper.tokenizer import Tokenizer

    dll = whisper._windows_dll_path(torch)
    model = whisper._load(device, 3)
    tokenizer = Tokenizer(
        model.hf_tokenizer, model.model.is_multilingual, language="en", task="transcribe"
    )

    def call(task):
        # Keep the Windows DLL search handle alive through all lazy CT2 calls.
        _ = dll
        source, guide = (Path(task[key]) for key in ("source", "guide"))
        if sha(source) != task["source_sha256"] or sha(guide) != task["guide_sha256"]:
            raise ValueError("Changed audio for alternative scoring")
        voice, ambient = link(sound(guide)), highpass(link(sound(source)), 180.0)
        if len(ambient) != len(voice):
            raise ValueError("Wrong timing")
        results = {}
        for row in task["rows"]:
            a, b = row["start"], row["end"]
            if not 0 <= a < b <= len(voice):
                raise ValueError("Invalid region")
            v, p = voice[a:b], ambient[a:b]
            try:
                views = [
                    _scores(model, tokenizer, y, row["options"])
                    for y in (v, p, 0.72 * v + 0.28 * p)
                ]
                results[row["key"]] = {"scores": views}
            except (ValueError, IndexError, RuntimeError) as exc:
                results[row["key"]] = {"error": str(exc)[:150]}
        return dict(regions=results)

    return call


def apply(clips, tasks, jobs):
    blocks = {c["id"]: c for c in clips}
    pending = []
    for t in tasks:
        c = blocks[t["key"]]
        lookup = {q["key"]: q for q in c["cues"]}
        rows = []
        for entry in t["entries"]:
            if len(entry.get("options", [])) <= 1:
                continue
            q = lookup[entry["key"]]
            rows.append(
                dict(
                    key=q["key"],
                    start=round(q["start"] * SR),
                    end=round(q["end"] * SR),
                    options=entry["options"],
                )
            )
        if rows:
            pending.append(
                dict(
                    key=c["id"],
                    rows=rows,
                    source=c["source"],
                    guide=c["guide"],
                    source_sha256=sha(Path(c["source"])),
                    guide_sha256=sha(Path(c["guide"])),
                )
            )
    records = jobs.run("evidence", "english_evidence", pending)
    for t in tasks:
        rec = records.get(t["key"])
        if rec is None:
            continue
        c = blocks[t["key"]]
        c["seconds"] += rec["seconds"]
        if rec["status"] != "ok":
            c["failures"]["english_evidence"] = rec["result"]
            c["reasons"].append("english_evidence_failed")
            continue
        changes = []
        observed = rec["result"]["regions"]
        for i, row in enumerate(t["entries"]):
            info = observed.get(row["key"])
            if not info:
                continue
            if "scores" in info:
                chosen = adjust(row, info["scores"])
                t["entries"][i] = chosen
                changes.append(dict(original=row, selected=chosen, scores=info["scores"]))
            else:
                c["reasons"].append("english_evidence_unavailable")
                changes.append(dict(original=row, error=info.get("error")))
        c["english_evidence"] = changes
