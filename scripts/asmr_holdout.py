"""Freeze metadata-only holdouts for automatic ASMR replacement.

The catalog author declares which works and ranges can be used. Neither
language detection nor a speech/quality check is performed on a candidate.
Only selected windows are decoded. The input audio is never modified.
The default panel is 18 Japanese and 18 English excerpts. Unrequested
languages are skipped before any recording path is resolved or opened.

python scripts/asmr_holdout.py inspect --catalog sources.ja.json sources.en.json --exclude development.json
python scripts/asmr_holdout.py freeze --catalog sources.ja.json sources.en.json --exclude development.json --out set-a
python scripts/asmr_holdout.py verify set-a/manifest.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import struct
import sys
import tempfile
from collections import Counter
from pathlib import Path

import numpy as np
import scipy
import soundfile as sf
from scipy.signal import resample_poly

RATE = 48_000
DEFAULT_LANGUAGES = ("ja", "en")
DEFAULT_PER_LANGUAGE = 18
SCHEMA = "asmr-holdout-v1"
FIELDS = (
    "work_id",
    "recording_id",
    "name",
    "audio_derivative",
    "author",
    "author_id",
    "author_evidence",
    "author_relation",
    "language",
    "language_evidence",
    "triggers",
    "trigger_evidence",
    "origin",
    "permission",
    "license",
    "license_url",
    "allowed",
    "uncertainties",
)


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def rank(*keys) -> str:
    """Stable seeded shuffle keys, independent of catalog order and Python RNG versions."""
    data = json.dumps(keys, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def require(condition, message: str):
    if not condition:
        raise ValueError(message)


def norm_id(value: str) -> str:
    return re.sub(r"rj0+(?=\d)", "rj", value.casefold())


def intervals(allowed, frames: int, rate: int):
    """Convert disjoint, half-open ranges in seconds to contained source frames."""
    require(isinstance(allowed, list) and allowed, "Declare nonempty 'allowed' ranges")
    last = 0
    result = []
    for a, b in allowed:
        lo = math.ceil(a * rate)
        hi = frames if b is None else math.floor(b * rate)
        require(0 <= last <= lo < hi <= frames, "Invalid, overlapping, or unsorted range")
        result.append([lo, hi])
        last = hi
    return result


def recording(row: dict, catalog: Path, blocked: dict) -> dict:
    for key in (
        "path",
        "work_id",
        "author",
        "author_id",
        "language",
        "language_evidence",
        "trigger_evidence",
        "origin",
        "license",
    ):
        require(isinstance(row.get(key), str) and row[key].strip(), f"Missing field {key}")
    require(re.fullmatch(r"[a-z]{2,3}(?:-[a-zA-Z]{2,4})?", row["language"]), "Language code")
    hints = row.get("triggers")
    require(
        isinstance(hints, list) and hints and all(isinstance(x, str) and x.strip() for x in hints),
        "Declare trigger hints",
    )
    require(row.get("author_relation") in {"new", "seen", "unknown"}, "Author relation")
    require(row.get("permission") in {"open", "local"}, "Explicit permission required")
    if row["permission"] == "open":
        require(
            row.get("license_url") and row["origin"].startswith(("https://", "http://")),
            "Open works need origin and license links",
        )
    path = (catalog.parent / row["path"]).resolve()
    require(path.is_file(), f"Missing source file for {row['work_id']}")
    name = row["work_id"]
    identifiers = [
        str(path),
        name,
        row.get("recording_id", ""),
        row["origin"],
        row.get("name", ""),
        row.get("audio_derivative", ""),
    ]
    label = " ".join(norm_id(x) for x in identifiers)
    for key in blocked["work_ids"]:
        require(norm_id(key) not in label, f"Development or excluded work {key}")
    if row["author_relation"] == "new":
        authors = {norm_id(row[k]) for k in ("author", "author_id")}
        known = {norm_id(x) for x in blocked.get("known_authors", [])}
        require(not authors.intersection(known), f"Known author marked new for {name}")
    info = sf.info(path)
    require(info.channels in (1, 2), f"Need mono/stereo input for {name}")
    ranges = intervals(row.get("allowed"), info.frames, info.samplerate)
    digest = sha256(path)
    require(digest not in blocked.get("sha256", []), f"Excluded source bytes for {name}")
    if row.get("sha256"):
        require(digest == row["sha256"], f"Declared source digest changed for {name}")
    return {
        **{k: row[k] for k in FIELDS if k in row},
        "recording_id": row.get("recording_id") or digest[:20],
        "source": str(path),
        "source_sha256": digest,
        "allowed_frames": ranges,
        "source_rate": info.samplerate,
        "source_frames": info.frames,
        "source_channels": info.channels,
        "source_format": info.format,
        "source_subtype": info.subtype,
    }


def load_pool(
    catalogs: list[Path],
    excluded: Path,
    languages: list[str] | tuple[str, ...] = DEFAULT_LANGUAGES,
) -> list[dict]:
    """Apply the language scope before touching any recording or its metadata."""
    requested = set(languages)
    require(requested, "Empty language scope")
    blocked = read_json(excluded)
    require(isinstance(blocked.get("work_ids"), list), "Missing exclusion work_ids")
    pool = []
    for path in catalogs:
        for i, row in enumerate(read_json(path)["sources"]):
            try:
                if not isinstance(row, dict) or not isinstance(row.get("language"), str):
                    raise ValueError("Missing language code")
                if row["language"] not in requested:
                    continue
                pool.append(recording(row, path, blocked))
            except (KeyError, TypeError, ValueError) as e:
                raise ValueError(f"{path.name} entry {i}: {e}") from e
    require(pool, "Empty catalog")
    for key in ("recording_id", "source_sha256"):
        require(len({x[key] for x in pool}) == len(pool), f"Duplicate {key} in catalogs")
    return sorted(pool, key=lambda x: x["source_sha256"])


def slots(entry: dict, seconds: int, gap: int, split: str):
    # The interval assignment does not depend on either selection seed.
    # Use opposite, contiguous halves. Give each side a chance at either end.
    rate = entry["source_rate"]
    width, stride = seconds * rate, (seconds + gap) * rate
    key = entry["source_sha256"]
    for left, right in entry["allowed_frames"]:
        count = (right - left + gap * rate) // stride
        if not count:
            continue
        spare = right - left - (count - 1) * stride - width
        offset = int(rank("offset", key, left, right), 16) % (spare + 1)
        side = "AB"[int(rank("side", key, left, right), 16) % 2]
        for n in range(count):
            if (n < (count + 1) // 2) == (side == split):
                yield left + offset + n * stride


def draw(pool: list[dict], spec: dict):
    """Balance contributors, then works, then source recordings, before random ties."""
    selected = []
    split = spec["split"]
    seed = spec["seeds"][split]
    for language in spec["languages"]:
        candidates = []
        for entry in pool:
            if entry["language"] != language:
                continue
            for start in slots(entry, spec["seconds"], spec["gap"], split):
                key = rank(split, seed, entry["source_sha256"], start)
                candidates.append((key, entry, start))
        want = spec["per_language"]
        require(len(candidates) >= want, f"{language}: only {len(candidates)} slots for {want}")
        used = Counter()

        def priority(item):
            key, entry, _ = item
            return (*(used[k, entry[k]] for k in ("author_id", "work_id", "recording_id")), key)

        for _ in range(want):
            item = min(candidates, key=priority)
            candidates.remove(item)
            key, entry, start = item
            for field in ("author_id", "work_id", "recording_id"):
                used[field, entry[field]] += 1
            selected.append((key, entry, start))
    return sorted(selected, key=lambda x: rank("order", seed, x[0]))


def wave_bytes(entry: dict, start: int, seconds: int) -> bytes:
    """Decode only a selected interval. No VAD, labels, gain, or selection feedback."""
    sr = entry["source_rate"]
    n = seconds * sr
    left = next(
        (a for a, b in entry["allowed_frames"] if a <= start and start + n <= b),
        None,
    )
    require(left is not None, "Excerpt falls outside permitted ranges")
    with sf.SoundFile(entry["source"]) as f:
        require(f.samplerate == sr and f.frames == entry["source_frames"], "Source changed")
        # Permit MPEG bit reservoirs to settle before the retained samples.
        warmup = min(start - left, 2 * sr) if entry["source_format"] == "MP3" else 0
        f.seek(start - warmup)
        x = f.read(warmup + n, always_2d=True, dtype="float32")[warmup:]
    require(len(x) == n and np.isfinite(x).all(), "Invalid source interval")
    if sr != RATE:
        x = resample_poly(x, RATE, sr, axis=0)
    if x.shape[1] == 1:
        x = np.repeat(x, 2, axis=1)
    require(x.shape == (seconds * RATE, 2) and np.isfinite(x).all(), "Decode mismatch")
    # Explicit RIFF avoids a changing creation time in libsndfile's float PEAK chunk.
    data = x.astype("<f4", copy=False).tobytes()
    fmt = struct.pack("<HHIIHHH", 3, 2, RATE, RATE * 8, 8, 32, 0)
    body = b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt
    body += struct.pack("<4sII4sI", b"fact", 4, len(x), b"data", len(data))
    return b"RIFF" + struct.pack("<I", len(body) + len(data)) + body + data


def item_record(entry: dict, start: int, spec: dict, key: str, data: bytes) -> dict:
    uid = f"{spec['split']}-{key[:12]}"
    n = spec["seconds"] * entry["source_rate"]
    return {
        "id": uid,
        "path": f"wav/{uid}.wav",
        **entry,
        "start_frame": start,
        "end_frame": start + n,
        "start_s": start / entry["source_rate"],
        "duration_s": spec["seconds"],
        "channel_layout": "stereo" if entry["source_channels"] == 2 else "dual-mono",
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def tool_versions():
    return {
        "python": sys.version.split()[0],
        "soundfile": sf.__version__,
        "libsndfile": sf.__libsndfile_version__,
        "numpy": np.__version__,
        "scipy": scipy.__version__,
    }


def locked(path: Path):
    return {"path": str(path.resolve()), "sha256": sha256(path)}


def validate_spec(spec):
    languages = spec["languages"]
    require(languages and len(languages) == len(set(languages)), "One quota per language")
    require(
        all(re.fullmatch(r"[a-z]{2,3}(?:-[a-zA-Z]{2,4})?", lang) for lang in languages),
        "Invalid requested language code",
    )
    require(spec["seeds"]["A"] != spec["seeds"]["B"], "Independent seeds required")
    require(12 <= spec["seconds"] <= 24 and spec["gap"] >= 1, "Invalid duration or guard")
    require(spec["per_language"] >= 1, "Empty quota")


def inspect_pool(pool: list[dict], spec: dict):
    results = {}
    for lang in sorted({x["language"] for x in pool} | set(spec["languages"])):
        group = [x for x in pool if x["language"] == lang]
        results[lang] = {
            "works": len({x["work_id"] for x in group}),
            "recordings": len(group),
            "known_credits": len(
                {x["author_id"] for x in group if x["author_relation"] != "unknown"}
            ),
            "unknown_recordings": sum(x["author_relation"] == "unknown" for x in group),
            "slots": {
                split: sum(1 for x in group for _ in slots(x, spec["seconds"], spec["gap"], split))
                for split in "AB"
            },
        }
    return results


def check_overlap(items, other=()):
    intervals_by_source = {}
    for item in [*items, *other]:
        first, end = item["start_frame"], item["end_frame"]
        key = item["source_sha256"]
        for a, b in intervals_by_source.get(key, []):
            require(end <= a or b <= first, "Overlapping windows")
        intervals_by_source.setdefault(key, []).append((first, end))


def counts(items):
    return {
        "samples": len(items),
        "languages": dict(Counter(x["language"] for x in items)),
        "work_count": len({x["work_id"] for x in items}),
        "recording_count": len({x["recording_id"] for x in items}),
        "author_relation_samples": dict(Counter(x["author_relation"] for x in items)),
        "author_count_known": len(
            {x["author_id"] for x in items if x["author_relation"] != "unknown"}
        ),
        "identical_file_excess": len(items) - len({x["sha256"] for x in items}),
    }


def freeze(args, pool, spec):
    dest = args.out.resolve()
    require(not dest.exists(), f"Refusing to overwrite {dest}")
    selected = draw(pool, spec)
    meta = {
        "schema": SCHEMA,
        "selection": spec,
        "catalogs": [locked(x) for x in args.catalog],
        "exclusions": locked(args.exclude),
        "sampler_sha256": sha256(Path(__file__)),
        "pipeline_lock": locked(args.pipeline_lock) if args.pipeline_lock else None,
        "tools": tool_versions(),
        "sample_rate": RATE,
        "subtype": "FLOAT",
        "channels": 2,
        "interval_convention": "[start_frame,end_frame) at source_rate",
        "conversion": "SoundFile decode, scipy resample_poly if required, no gain",
        "caveats": [
            "Each utterance, language and trigger is unverified at window level.",
            "Speaker counts are catalog credits, not independently verified identities.",
            "All windows, including silence, duplicated content or no speech, must be reported.",
            "B uses disjoint ranges, but may share authors and recordings with A.",
            "Local sources are for private evaluation only. Retain attribution for open works.",
        ],
    }
    dest.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".holdout-") as temp:
        stage = Path(temp)
        (stage / "wav").mkdir()
        items = []
        for key, entry, start in selected:
            data = wave_bytes(entry, start, spec["seconds"])
            item = item_record(entry, start, spec, key, data)
            path = stage / item["path"]
            with path.open("xb") as f:
                f.write(data)
            require(sha256(path) == item["sha256"], "Write mismatch")
            info = sf.info(path)
            require(
                info.samplerate == RATE
                and info.channels == 2
                and info.frames == spec["seconds"] * RATE
                and info.subtype == "FLOAT",
                "Invalid output wave",
            )
            items.append(item)
        check_overlap(items)
        meta["summary"] = counts(items)
        meta["items"] = items
        path = stage / "manifest.json"
        path.write_bytes((json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        digest = sha256(path)
        (stage / "manifest.sha256").write_text(digest + "  manifest.json\n", encoding="ascii")
        stage.rename(dest)
    return {"manifest": str(dest / "manifest.json"), "sha256": digest, **meta["summary"]}


def sealed(path: Path):
    digest = sha256(path)
    require(
        path.with_suffix(".sha256").read_text(encoding="ascii").split()[0] == digest,
        "Frozen manifest changed",
    )
    doc = read_json(path)
    require(doc["schema"] == SCHEMA, "Unknown manifest schema")
    return doc, digest


def verify(path: Path, against=None):
    doc, digest = sealed(path)
    require(doc["sampler_sha256"] == sha256(Path(__file__)), "Sampler changed since freeze")
    spec = doc["selection"]
    validate_spec(spec)
    for obj in [*doc["catalogs"], doc["exclusions"], doc["pipeline_lock"]]:
        if obj:
            require(sha256(Path(obj["path"])) == obj["sha256"], "Changed catalog or lock")
    pool = load_pool(
        [Path(x["path"]) for x in doc["catalogs"]],
        Path(doc["exclusions"]["path"]),
        spec["languages"],
    )
    items = doc["items"]
    require(doc["summary"] == counts(items), "Incorrect summary")
    for item, (key, entry, start) in zip(items, draw(pool, spec), strict=True):
        expected = item_record(entry, start, spec, key, wave_bytes(entry, start, spec["seconds"]))
        require(item == expected, "Replay selected different metadata, ranges or audio")
        require(sha256(path.parent / expected["path"]) == expected["sha256"], "Changed audio")
    other = sealed(against)[0]["items"] if against else []
    check_overlap(items, other)
    return {
        "manifest_sha256": digest,
        "reproduced_wav_count": len(items),
        "versions_match": doc["tools"] == tool_versions(),
        "compared_with": len(other),
        "overlaps": 0,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="mode", required=True)
    for command in ("inspect", "freeze"):
        p = subs.add_parser(command)
        p.add_argument("--catalog", nargs="+", type=Path, required=True)
        p.add_argument("--exclude", type=Path, required=True)
        p.add_argument("--languages", nargs="+", default=list(DEFAULT_LANGUAGES))
        p.add_argument("--per-language", type=int, default=DEFAULT_PER_LANGUAGE)
        p.add_argument("--seconds", type=int, default=18)
        p.add_argument("--gap", type=int, default=2)
        p.add_argument("--split", choices=["A", "B"], default="A")
        p.add_argument("--seed-a", type=int, default=20261219)
        p.add_argument("--seed-b", type=int, default=20261220)
        if command == "freeze":
            p.add_argument("--out", type=Path, required=True)
            p.add_argument("--pipeline-lock", type=Path)
    p = subs.add_parser("verify")
    p.add_argument("manifest", type=Path)
    p.add_argument("--against", type=Path)
    args = parser.parse_args(argv)
    if args.mode == "verify":
        result = verify(args.manifest, args.against)
    else:
        spec = {
            "split": args.split,
            "seconds": args.seconds,
            "gap": args.gap,
            "languages": args.languages,
            "per_language": args.per_language,
            "seeds": {"A": args.seed_a, "B": args.seed_b},
        }
        validate_spec(spec)
        pool = load_pool(args.catalog, args.exclude, spec["languages"])
        result = inspect_pool(pool, spec) if args.mode == "inspect" else freeze(args, pool, spec)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
