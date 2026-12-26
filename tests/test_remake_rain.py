"""Synthetic safety, support and reproducibility checks for optional rain protection."""

import json

import numpy as np
import pytest
from scipy import signal

from src.asmr_remake.rain import protect_rain

SR = 48_000


def _fixture():
    """Synthetic, mildly fluctuating stereo texture with two centered phrases."""
    rng = np.random.default_rng(8819)
    frames = 4 * SR
    t = np.arange(frames) / SR
    noise = rng.normal(size=(frames, 2))
    noise = signal.lfilter([1.0], [1.0, -0.78], noise, axis=0)
    noise = signal.lfilter([1.0], [1.0, -0.62], noise, axis=0)
    noise /= np.std(noise, axis=0, keepdims=True)
    noise *= 0.0015 * (1 + 0.22 * np.sin(2 * np.pi * 2.3 * t[:, None]))
    mid = noise[:, 0]
    side = noise[:, 1] * 0.35
    ambient = np.column_stack((mid + side, mid - side)).astype(np.float32)
    cues = [
        dict(start=0.7, end=1.48, speech_start=0.76, speech_end=1.42, status="replaced"),
        dict(start=1.72, end=1.94, status="protected"),
        dict(start=2.30, end=3.25, speech_start=2.34, speech_end=3.20, status="replaced"),
    ]
    guide = np.zeros_like(ambient)
    bed = ambient.copy()
    voice = np.zeros_like(ambient)
    for c in cues:
        if c["status"] != "replaced":
            continue
        a, z = round(c["speech_start"] * SR), round(c["speech_end"] * SR)
        u = t[a:z]
        old = 0.042 * (np.sin(2 * np.pi * 510 * u) + 0.42 * np.sin(2 * np.pi * 870 * u))
        guide[a:z] = old[:, None]
        voice[a:z] = 0.028 * np.sin(2 * np.pi * 373 * u[:, None])
        bed[a:z] *= 0.07
    return ambient + guide, guide, bed, cues, voice, ambient


def test_repair_has_support_and_respects_waveforms_and_dtype():
    x, q, b, c, v, a = _fixture()
    b = b.astype(np.float64)
    b[64, 0] = -0.0
    b[130, 1] += 1.0e-13
    snapshots = [z.copy() for z in (x, q, b, v)]
    y, d = protect_rain(x, q, b, c, voice=v)
    assert d["applied"] == 2 and d["changed"] and d["reason"] == "active"
    assert d["segments"][1]["reason"] == "not_replaced"
    assert y.dtype == b.dtype and not np.shares_memory(y, b)
    assert np.isfinite(y).all()
    assert json.loads(json.dumps(d, allow_nan=False)) == d
    keep = np.ones(len(b), bool)
    for row in d["segments"]:
        if not row["changed"]:
            continue
        i, j = row["start_frame"], row["end_frame"]
        keep[i + 1 : j - 1] = False
        portion = slice(i + int(0.12 * SR), j - int(0.12 * SR))
        # True phase is unknown. Test reduction in envelope loss without claiming exact recovery.
        restored = np.std(y[portion])
        assert np.std(b[portion]) < restored
        assert 0.4 * np.std(a[portion]) < restored < 1.5 * np.std(a[portion])
    assert y[keep].tobytes() == b[keep].tobytes()
    assert all(np.array_equal(z, s) for z, s in zip((x, q, b, v), snapshots, strict=True))
    # Input order, inessential metadata and global RNG state do not select a different sample.
    reordered = [dict(row, unrelated="ignored") for row in reversed(c)]
    repeat, _ = protect_rain(x, q, b, reordered, voice=v)
    assert np.array_equal(y, repeat)


def test_no_loss_no_synthesis():
    x, q, _, c, v, a = _fixture()
    y, d = protect_rain(x, q, a, c, voice=v)
    assert np.array_equal(y, a)
    assert d["reason"] == "no_significant_loss"
    assert not d["changed"] and d["applied"] == 0


@pytest.mark.parametrize("scene", ["zero", "white", "one_ear", "no_guide", "no_context", "short"])
def test_insufficient_evidence_leaves_bed_unchanged(scene):
    x, q, b, c, _, a = _fixture()
    if scene == "zero":
        x = q.copy()
        b.fill(0)
    elif scene == "white":
        rng = np.random.default_rng(517)
        x = q + rng.normal(0, 0.002, q.shape).astype(np.float32)
    elif scene == "one_ear":
        q[:, 1] = 0
        x = a + q
    elif scene == "no_guide":
        q.fill(0)
    elif scene == "no_context":
        c.extend(
            [
                dict(start=0, end=0.70, status="failed"),
                dict(start=3.25, end=4.0, status="protected"),
            ]
        )
    elif scene == "short":
        x, q, b = x[:SR], q[:SR], b[:SR]
        c = [dict(start=0.7, end=0.9, status="replaced")]
    y, d = protect_rain(x, q, b, c)
    assert np.array_equal(y, b)
    assert not d["changed"] and d["applied"] == 0
    json.dumps(d, allow_nan=False)


def test_no_permission_from_unknown_or_partial_status():
    x, q, b, c, _, _ = _fixture()
    for statuses in (("failed", "review", "partial"), ("protected", None, "speech")):
        rows = [dict(row, status=s) for row, s in zip(c, statuses, strict=True)]
        if rows[1]["status"] is None:
            rows[1].pop("status")
        y, d = protect_rain(x, q, b, rows)
        assert np.array_equal(y, b) and not d["changed"]
        assert d["reason"] == "no_replaced_windows"


def test_protected_overlay_vetoes_repair():
    x, q, b, c, _, _ = _fixture()
    c.append(dict(start=0.95, end=1.0, status="protected"))
    y, d = protect_rain(x, q, b, c)
    assert d["segments"][0]["reason"] == "overlap_protection"
    assert np.array_equal(b[: 2 * SR], y[: 2 * SR])


def test_headroom_guard_is_per_replacement():
    x, q, b, c, v, _ = _fixture()
    v[SR, 1] = 1.0
    y, d = protect_rain(x, q, b, c, voice=v)
    assert d["applied"] == 1
    assert d["segments"][0]["reason"] == "insufficient_headroom"
    assert d["segments"][2]["changed"]
    assert np.array_equal(b[: 2 * SR], y[: 2 * SR])


def test_empty_or_unsupported_input():
    z = np.zeros((0, 2), np.float32)
    y, d = protect_rain(z, z, z, [])
    assert y.shape == z.shape and not d["changed"]
    x = np.zeros((SR, 2), np.float32)
    for audio in (x[:-1], x[:, 0], x.astype("int16"), x + np.nan, x + np.inf):
        with pytest.raises(ValueError):
            protect_rain(x, audio, x, [])
        with pytest.raises(ValueError):
            protect_rain(x, x, x, [], voice=audio)
    with pytest.raises(ValueError):
        protect_rain(x, x, x, [], sr=16000)


@pytest.mark.parametrize(
    "row",
    [
        dict(start=-1, end=0.2),
        dict(start=0.7, end=0.4),
        dict(start=0.7, end=1.1),
        dict(start=0, end=0.1, speech_end=0.3),
        dict(start=0.7, end=0.9, speech_start=np.nan),
        dict(end=0.2),
        dict(start=0.45, end=0.61),
    ],
)
def test_invalid_or_overlapping_windows(row):
    x = np.zeros((SR, 2), np.float32)
    cues = [dict(row, status="replaced"), dict(start=0.4, end=0.6, status="replaced")]
    with pytest.raises(ValueError):
        protect_rain(x, x, x, cues)
