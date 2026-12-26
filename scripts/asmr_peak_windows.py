"""Count replaced cues above guide +2 dB across sliding RMS windows.

Run: python scripts/asmr_peak_windows.py RUN_DIR
Use one complete --stems run with details, guides and layers. Each signal's
peak is the maximum over both ears and every full window at one-sample hops.
Only aggregate counts are printed. These measure sensitivity to window length,
not listener preference. No files are changed.
"""

import argparse
import json
from pathlib import Path

import numpy as np
from scipy.io import wavfile

SR = 48000
WINDOWS_MS = (10, 20, 40)


def read_stem(path):
    rate, audio = wavfile.read(path, mmap=True)
    if rate != SR or audio.dtype != np.float32 or audio.shape[1:] != (2,):
        raise ValueError("Expected 48 kHz stereo float32 workflow stems")
    return audio


def peak_power(audio):
    energy = np.vstack((np.zeros(2), np.cumsum(np.square(audio, dtype=np.float64), axis=0)))
    peaks = []
    for ms in WINDOWS_MS:
        width = SR * ms // 1000
        peaks.append(np.max(energy[width:] - energy[:-width]) / width)
    return np.array(peaks)


def summarize(root):
    details = sorted((root / "details").glob("*.json"))
    if not details:
        raise ValueError("No run details found")
    counts = np.zeros(len(WINDOWS_MS), dtype=int)
    total = any_window = all_windows = excluded = 0
    for path in details:
        for block in json.loads(path.read_text(encoding="utf-8-sig")):
            cues = [c for c in block["cues"] if c.get("status") == "replaced"]
            if not cues:
                continue
            key = block["id"]
            if not key or any(ch in key for ch in "/\\:"):
                raise ValueError("Expected a single block identifier")
            voice = read_stem(root / "layers" / f"{key}-voice.wav")
            guide = read_stem(root / "guides" / f"{key}.wav")
            if len(voice) != len(guide):
                raise ValueError("Voice and guide lengths differ")
            for cue in cues:
                start, end = (round(cue[t] * SR) for t in ("start", "end"))
                if not 0 <= start < end <= len(voice):
                    raise ValueError("Cue outside stems")
                if end - start < SR * max(WINDOWS_MS) // 1000:
                    excluded += 1
                    continue
                v = peak_power(voice[start:end])
                g = peak_power(guide[start:end])
                if not np.isfinite([v, g]).all() or np.any(g <= 0):
                    excluded += 1
                    continue
                hit = v > g * 10 ** (2 / 10)  # Power ratio for +2 dB.
                counts += hit
                total += 1
                any_window += int(hit.any())
                all_windows += int(hit.all())
    return dict(evaluated=total, excluded=excluded, above_2db_by_ms=dict(zip(WINDOWS_MS, counts.tolist())),
                any_window=any_window, all_windows=all_windows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    print(json.dumps(summarize(parser.parse_args().run_dir)))
