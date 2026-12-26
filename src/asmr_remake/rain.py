"""Optional restoration of continuous rain-like noise in a short 48 kHz render block.

This estimates a missing sound field, not the original rain waveform. It requires
stationary context around the edits and a center-dominant speech guide. No donor
clips, input identifiers, saved states, speech models or device discovery are used.
"""

from __future__ import annotations

import hashlib
from typing import Any

import numpy as np
from scipy import ndimage, signal

__all__ = ["protect_rain"]


SR = 48000
N = 960
H = 240
T = H / SR
EPS = 1e-20


def _db(y):
    return 10 * np.log10(np.maximum(y, EPS))


def _smooth(x, k, t):
    return ndimage.uniform_filter(x, size=(k, t), mode="nearest")


def _step(x, a, b):
    u = np.clip((x - a) / (b - a), 0, 1)
    return u * u * (3 - 2 * u)


def _ms(x):
    return np.stack((x.mean(axis=1), 0.5 * (x[:, 0] - x[:, 1])))


def _stft(x):
    return signal.stft(x, SR, nperseg=N, noverlap=N - H)


def _rspan(keep):
    boundaries = np.diff(np.r_[False, keep, False].astype(int))
    return list(zip(np.flatnonzero(boundaries > 0), np.flatnonzero(boundaries < 0), strict=True))


def _support(f, t, p, cues):
    """Select stationary speech-free runs, excluding marked events and spectral outliers."""
    speech = np.zeros(len(t), bool)
    background = (t >= 0.08) & (t <= t[-1] - 0.08)
    for c in cues:
        background &= ~((t >= c["start"] - 0.14) & (t <= c["end"] + 0.14))
        if c["status"] == "replaced":
            speech |= (t >= c.get("speech_start", c["start"])) & (
                t <= c.get("speech_end", c["end"])
            )
    if background.sum() * T < 0.5 or speech.sum() * T < 0.20:
        return None, dict(reason="short_context")

    def band(lo, hi, width=17):
        power = p[:, (f >= lo) & (f < hi), :].sum(axis=1, dtype=np.float64)
        return _db(ndimage.uniform_filter1d(power, width, axis=1, mode="nearest"))

    level = band(250, 7600)
    high = band(6500, 15000)
    low = band(70, 250)
    broad = band(300, 14000, 3)
    voice = ndimage.maximum_filter1d((level[2] - level[0] >= -20).astype(np.uint8), 29)
    quiet = background & ~voice.astype(bool)
    if quiet.sum() * T < 0.42:
        return None, dict(reason="guide_activity")
    # Exclude strong local speech, rubbing, separate impacts and sudden event onsets.
    # Only local, low-level rain variations below the high-amplitude outlier gates remain.
    accept = quiet.copy()
    for arr, threshold in ((level[0], 3.0), (high[0], 3.5), (low[0], 5.0), (broad[0], 7.5)):
        center = np.median(arr[quiet])
        accept &= (arr <= center + threshold) & (arr >= center - 6.0)
    impulse = broad[0] > np.median(broad[0, quiet]) + 8.0
    accept &= ~ndimage.maximum_filter1d(impulse.astype(np.uint8), 15).astype(bool)
    runs = [(i, j) for i, j in _rspan(accept) if j - i >= 14]
    accept[:] = False
    for i, j in runs:
        accept[i:j] = True
    detail = dict(
        seconds=round(float(accept.sum() * T), 3),
        runs=[[round(float(t[i]), 4), round(float(t[j - 1]), 4)] for i, j in runs],
    )
    if detail["seconds"] < 0.42 or len(runs) < 2:
        return None, dict(reason="too_few_stable_runs", **detail)
    # Require supporting evidence on *both* sides, including failed/protected speech markers in the exclusions.
    detail["eligible"] = []
    for idx, c in enumerate(cues):
        if c["status"] != "replaced":
            continue
        if min(np.sum(accept & (t < c["start"])), np.sum(accept & (t > c["end"]))) * T >= 0.12:
            detail["eligible"].append(idx)
    if not detail["eligible"]:
        return None, dict(reason="missing_context_on_one_side", **detail)
    focus = speech & (level[2] >= np.median(level[2, speech]))
    freq = (f >= 800) & (f < 7600)
    power = p[0, freq, :]
    flat = _db(np.exp(np.mean(np.log(power + EPS), axis=0)) / (np.mean(power, axis=0) + EPS))
    level_short = _db(power.sum(axis=0))
    lo, hi = np.percentile(level_short[accept], [10, 90])
    vals = dict(
        floor=float(np.median(level[0, accept])),
        spread=float(hi - lo),
        flatness=float(np.median(flat[accept])),
        upper=float(np.median(high[0, accept] - level[0, accept])),
        side=float(np.median(level[1, accept] - level[0, accept])),
        drift=float(np.median(level[1, focus]) - np.median(level[1, accept])),
        contrast=float(np.median(level[0, focus]) - np.median(level[0, accept])),
        centered=float(np.median(level[2, focus] - level[3, focus])),
        stability=float(np.ptp(np.percentile(level[0, background], [20, 75]))),
    )
    detail.update(vals)
    # Conservatively require a broad, textured rain-like floor. A flat synthetic
    # noise source is a negative control when distinct rain evidence is absent.
    if not (
        -84 < vals["floor"] < -35
        and 2 < vals["spread"] < 10
        and -12 < vals["flatness"] < -4.5
        and -23 < vals["upper"] < -6
        and -21 < vals["side"] < -1
        and vals["stability"] < 6
    ):
        return None, dict(reason="no_stable_rain", **detail)
    if abs(vals["drift"]) > 3.2 or vals["centered"] < 19.5 or vals["contrast"] < 7:
        return None, dict(reason="uncertain_center", **detail)
    return (accept, speech, focus), detail


def _direction(m, s, q, p, f, keep, focus):
    """Dominant centered bins must not show coherent lateral voice in local time tiles."""
    mask = p[2] > 40 * np.maximum(np.median(p[0][:, keep], axis=1, keepdims=True), EPS)
    mask &= focus[None] & ((f > 200) & (f < 7200))[:, None]
    rows, cols = np.nonzero(mask)
    if len(rows) < 50:
        return 0.0, 0.0, len(rows)

    def ratio(x, y):
        a = x[mask].astype(np.complex128)
        b = y[mask].astype(np.complex128)
        dot = a.conj() * b
        w = abs(a) ** 2
        mass = float(w.sum())
        group = cols // 50

        def total(x):
            return np.bincount(group, weights=x)

        num = total(dot.real) ** 2 + total(dot.imag) ** 2
        debiased = np.maximum(0, num - 4 * total(abs(dot) ** 2))
        return float(
            _db(
                max(
                    abs(dot.sum()) ** 2 / max(mass, EPS) ** 2,
                    np.sum(debiased / np.maximum(total(w), EPS)) / max(mass, EPS),
                )
            )
        )

    return ratio(m, s), ratio(q, s), len(rows)


def _envelope(s, p, w, f, keep):
    """Short-time modulation comes from current side-channel activity, never donor frames."""
    band = (f >= 800) & (f < 7600)
    # Match the robust range of same-recording short-time modulation after
    # subtracting the spread already present in the shaped Gaussian carrier.
    raw = _db(p[0, band, :].sum(axis=0))
    carrier = _db((abs(w[band]) ** 2).sum(axis=0))

    def span(values):
        low, high = np.percentile(values, [10, 90])
        return float(high - low)

    observed = span(raw[keep])
    noise = span(carrier)
    mod = float(np.clip(np.sqrt(max(0, observed**2 - noise**2)) / 2.56, 0, 2.8))
    # Above the encoder's side roll-off the low/mid differential signal
    # supplies event timing. Do not boost arbitrary isolated impacts.
    side_power = (abs(s[(f >= 400) & (f < 3800)]) ** 2).sum(axis=0)
    side = _db(side_power)
    z = np.clip((side - np.median(side[keep])) / max(0.8, span(side[keep]) / 2.56), -1.5, 1.75)
    z = ndimage.gaussian_filter1d(z, 0.65)
    profile = np.clip(z / max(np.std(z[keep]), 0.65), -1.4, 1.7)
    coeff = 1.05
    shape = 0.82 + 0.38 * _step(f[:, None], 950, 4500)
    logenv = np.clip(shape * profile[None] * mod * coeff, -3.8, 4.5)
    return 10 ** (logenv / 10), dict(
        observed_span=observed,
        carrier_span=noise,
        sigma=mod,
        envelope_min=float(logenv.min()),
        envelope_max=float(logenv.max()),
    )


def _decorrelate(change, guide):
    """Keep added fluctuations locally uncorrelated with the estimated speech component."""
    size = 960
    for ch in range(2):
        v = guide[:, ch].astype(np.float64)
        d = change[:, ch].astype(np.float64)
        vg = ndimage.uniform_filter1d(v * v, size, mode="constant")
        beta = ndimage.uniform_filter1d(v * d, size, mode="constant") / (vg + 1e-14)
        # Suppress the projection only for confidently active guide signal.
        change[:, ch] -= (beta * _step(_db(vg), -62, -48) * v).astype(change.dtype)
    return change


BANDS = ((250, 1200), (1200, 3600), (3600, 7200), (7200, 12000))


def _deficit(source, retained, clean, ids, cues):
    f, t, w = _stft(np.stack((source.mean(axis=1), retained.mean(axis=1))))
    power = abs(w) ** 2
    curves = []
    for lo, hi in BANDS:
        v = power[:, (f >= lo) & (f < hi), :].sum(axis=1, dtype=float)
        curves.append(_db(ndimage.uniform_filter1d(v, 7, axis=1)))
    diag = []
    accepted = []
    for idx in ids:
        c = cues[idx]
        marked = (t >= c.get("speech_start", c["start"])) & (t <= c.get("speech_end", c["end"]))
        if marked.sum() < 10:
            continue
        dropped = [
            float(np.quantile(v[0, clean], 0.20) - np.quantile(v[1, marked], 0.20)) for v in curves
        ]
        take = sum(d > 3.0 for d in dropped) >= 2
        if take:
            accepted.append(idx)
        diag.append(dict(index=idx, drops_db=dropped, active=take))
    return accepted, diag


def _same_time(source, guide, proposal, clean):
    """Use local residual phase only while it lies below the estimated rain floor."""
    f, t, z = _stft(np.stack([a.mean(axis=1) for a in (source, guide, proposal)]))
    m, q, target = z
    raw = m - q

    pq = _smooth(abs(q) ** 2, 7, 9)
    pr = _smooth(abs(raw) ** 2, 7, 9)
    cross = _smooth(raw * q.conj(), 7, 9)
    # Regularized local transfer removes the part predictable from speech.
    independent = raw - q * cross / (pq + EPS)
    p0 = np.maximum(_smooth(abs(m) ** 2, 7, 9), EPS)
    p = np.maximum(_smooth(abs(independent) ** 2, 7, 9), EPS)
    expected = np.median(p0[:, clean], axis=1, keepdims=True)
    coherent = abs(cross) / np.sqrt(np.maximum(pr * pq, EPS**2))
    # Recover only weak, diffuse residuals with a measured phase. Avoid
    # both pure numerical noise and tones dominated by recognizable voice.
    ok = (1 - _step(coherent, 0.27, 0.70)) * _step(_db(p) - _db(expected), -28, -18)
    ok *= 1 - _step(_db(p) - _db(expected), -4, 1)
    ok *= _step(f[:, None], 150, 350) * (1 - _step(f[:, None], 12500, 15500))
    energy = _db(p0) - _db(expected)
    ok *= 1 - _step(energy, 16, 27)
    ok = ndimage.gaussian_filter(ok, (1.0, 0.8))
    # The added texture never borrows raw neighboring waveforms.
    gain = np.minimum(3.5, np.sqrt(expected / p))
    wanted = independent * gain
    delta = ok * (wanted - target)
    delta[[0, -1]] = delta[[0, -1]].real
    adjust = signal.istft(delta, SR, nperseg=N, noverlap=N - H)[1][: len(source)]
    return _decorrelate(np.stack((adjust, adjust), axis=1), guide)


def _carrier(x, guide, f, z, p, keep, focus, detail):
    m, s, _, _, b, r = z

    # Side restoration uses the current-time difference. Steer away from
    # bins with large lateral deviations relative to the quiet distribution.
    old_side = _smooth(p[1], 5, 11)
    clean_side = np.median(old_side[:, keep], axis=1, keepdims=True)
    clean_mid = np.median(_smooth(p[0], 5, 11)[:, keep], axis=1, keepdims=True)
    stable = 1 - _step(
        abs(_db(np.median(old_side[:, focus], axis=1, keepdims=True)) - _db(clean_side)), 3, 9
    )
    available = (
        _step(_db(clean_side), -123, -102)
        * stable
        * (1 - _step(_db(clean_mid) - _db(clean_side), 16, 26))
    )
    limit = _step(f[:, None], 90, 200) * (1 - _step(f[:, None], 12400, 16400))
    lateral = (s - r) * available * limit * (1 - _step(_db(old_side) - _db(clean_side), 8, 15))
    # Estimate only long-term PSD from accepted frames. No frame, raw
    # waveform, phase or time order is replayed as texture.
    measured = p[0][:, keep]
    cap = np.quantile(measured, 0.94, axis=1, keepdims=True)
    spectrum = np.mean(np.minimum(measured, cap), axis=1, keepdims=True)
    spectrum = ndimage.gaussian_filter1d(spectrum, 1.2, axis=0)
    key = hashlib.sha256(np.ascontiguousarray(spectrum, dtype="<f4").tobytes()).digest()
    rng = np.random.default_rng(int.from_bytes(key[:8], "little") ^ 197)
    carrier = _stft(rng.standard_normal(len(x)).astype(np.float32))[2]
    amp = np.mean(abs(carrier) ** 2, axis=1, keepdims=True)
    shaped = carrier * np.sqrt(spectrum / np.maximum(amp, EPS))
    gain, stats = _envelope(s, p, shaped, f, keep)
    detail.update(stats)
    target = spectrum * gain
    # A fresh center component, not a side-channel phase clone, repairs
    # missing high frequencies even if the original side is band-limited.
    existing = _smooth(p[4], 5, 5)
    deficit = np.clip(1 - existing / np.maximum(target, EPS), 0.0, 1.0)
    # Smooth Wiener-like deficit on the time-frequency plane.
    add = np.sqrt(ndimage.gaussian_filter(deficit, (1.25, 1.05)))
    extra = shaped * add * np.sqrt(gain) * limit * _step(_db(spectrum), -127, -109)
    # Preserve the original spatial difference where possible.
    strength = 0.60 + (0.98 - 0.60) * _step(-detail["side"], 3.0, 10.0)
    extra *= strength
    detail["center_strength"] = float(strength)
    # Estimate a same-time ambient fraction from observed and expected
    # power. Strong guide bins have no phase copied from the source.
    ambient_like = 1 - _step(_db(_smooth(p[0], 3, 3)) - _db(spectrum), 0.0, 6.0)
    speech_weak = 1 - _step(_db(_smooth(p[2], 3, 3)) - _db(spectrum), -2.0, 4.0)
    retention = limit * ndimage.gaussian_filter(
        ambient_like * speech_weak * np.sqrt(deficit), (0.65, 0.6)
    )
    scale = np.sqrt(np.clip(1 - retention**2, 0, 1))
    extra = retention * (m - b) + scale * extra
    delta = np.stack((extra + lateral, extra - lateral))
    delta[:, [0, -1]] = delta[:, [0, -1]].real
    change = signal.istft(delta, SR, nperseg=N, noverlap=N - H)[1].T[: len(x)]
    return _decorrelate(change, guide)


def _phase_in(correction, cues, chosen):
    """Taper the two edges of each approved edit in the working array."""
    for idx in chosen:
        i, j = (round(cues[idx][k] * SR) for k in ("start", "end"))
        width = min(round(0.014 * SR), (j - i) // 3)
        if width < 2:
            correction[i:j] = 0.0
            continue
        w = np.sin(np.linspace(0.0, np.pi / 2, width))[:, None] ** 2
        correction[i : i + width] *= w
        correction[j - width : j] *= w[::-1]


def _analyse(x, q, base, cues):
    f, t, z = _stft(np.vstack((_ms(x), _ms(q), _ms(base))))
    p = abs(z) ** 2
    context, detail = _support(f, t, p, cues)
    if context is None:
        return None, None, detail
    keep, _, focus = context
    spatial, anchor, n = _direction(*z[:3], p, f, keep, focus)
    detail.update(spatial_db=spatial, anchor_db=anchor, anchors=n)
    if max(spatial, anchor) > -35:
        return None, None, dict(reason="lateral_voice", **detail)
    # A centered long phrase must never license a separate moving or faint voice.
    levels = _db(p[:, (f > 250) & (f < 7600), :].sum(axis=1, dtype=np.float64))
    floor = np.median(levels[0, keep])
    eligible = []
    local = []
    for idx in detail["eligible"]:
        c = cues[idx]
        inside = (t >= c["speech_start"]) & (t <= c["speech_end"])
        if inside.sum() < 10:
            continue
        peak = inside & (levels[2] >= np.median(levels[2, inside]))
        center = float(np.median(levels[2, peak] - levels[3, peak]))
        contrast = float(np.median(levels[2, peak]) - floor)
        leakage = max(_direction(*z[:3], p, f, keep, peak)[:2])
        ok = center >= 14 and contrast >= 6 and leakage <= -35
        local.append(
            dict(index=idx, center_db=center, contrast_db=contrast, leakage_db=leakage, active=ok)
        )
        if ok:
            eligible.append(idx)
    detail["local"] = local
    if not eligible:
        return None, None, dict(reason="uncertain_local_voice", **detail)
    chosen, diag = _deficit(x, base, keep, eligible, cues)
    detail.update(deficits=diag, actual=chosen)
    if not chosen:
        return None, None, dict(reason="no_significant_loss", **detail)
    delta = _carrier(x, q, f, z, p, keep, focus, detail)
    _phase_in(delta, cues, chosen)
    proposal = base.copy()
    for idx in chosen:
        i, j = (round(cues[idx][k] * SR) for k in ("start", "end"))
        proposal[i:j] = base[i:j] + delta[i:j]
    return proposal, keep, dict(reason="active", **detail)


def _candidate(x, guide, base, cues):
    # Let the multi-channel spectra leave scope before allocating the phase pass.
    proposal, clean, detail = _analyse(x, guide, base, cues)
    if proposal is None:
        return None, detail
    addition = _same_time(x, guide, proposal, clean)
    _phase_in(addition, cues, detail["actual"])
    for idx in detail["actual"]:
        i, j = (round(cues[idx][k] * SR) for k in ("start", "end"))
        proposal[i:j] += addition[i:j]
    return proposal, detail


def _timing(cues, frames):
    """Only a final replaced status authorizes a write. The other cues are exclusions."""
    edits = []
    segments = []
    for idx, c in enumerate(cues):
        try:
            start, end = float(c["start"]), float(c["end"])
            status = c.get("status")
            first = float(c.get("speech_start", start)) if status == "replaced" else start
            last = float(c.get("speech_end", end)) if status == "replaced" else end
            i, a, b, j = (round(k * SR) for k in (start, first, last, end))
        except (TypeError, KeyError, ValueError, OverflowError, AttributeError) as exc:
            raise ValueError(f"Invalid cue {idx}") from exc
        if not 0 <= i <= a < b <= j <= frames:
            raise ValueError(f"Cue {idx} is outside the block or has invalid speech bounds")
        editing = status == "replaced"
        segments.append(
            dict(
                index=idx,
                start_frame=i,
                end_frame=j,
                changed=False,
                reason="pending" if editing else "not_replaced",
            )
        )
        edits.append(
            dict(
                start=start,
                end=end,
                speech_start=first,
                speech_end=last,
                status="replaced" if editing else "protected",
            )
        )
    ordered = sorted(
        (r["start_frame"], r["end_frame"], r["index"]) for r in segments if r["reason"] == "pending"
    )
    if any(a[1] > b[0] for a, b in zip(ordered, ordered[1:], strict=False)):
        raise ValueError("Replacement windows overlap")
    for i, j, idx in ordered:
        if any(
            r["reason"] == "not_replaced" and r["end_frame"] > i and r["start_frame"] < j
            for r in segments
        ):
            segments[idx]["reason"] = "overlap_protection"
            edits[idx]["status"] = "protected"
    return edits, segments


def protect_rain(
    source: np.ndarray,
    guide: np.ndarray,
    bed: np.ndarray,
    cues: list[dict[str, Any]],
    sr: int = SR,
    *,
    voice: np.ndarray | None = None,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Return a copy of the bed plus a JSON-safe diagnostic report.

    Supply the full cue list for one short render block. Times use seconds.
    Explicit status="replaced" allows an edit between start and end. Optional
    speech_start and speech_end narrow the region used to establish a loss.
    All other cues are excluded from the background estimate and stay untouched.
    Pass the rendered target voice for a second peak check on the proposed mix.
    Inputs must be aligned, finite stereo floats. Ambiguous conditions abstain.
    """
    if sr != SR:
        raise ValueError("48 kHz audio required")
    x, q, raw = map(np.asarray, (source, guide, bed))
    new = None if voice is None else np.asarray(voice)
    for wave in (x, q, raw) if new is None else (x, q, raw, new):
        if wave.ndim != 2 or wave.shape[1] != 2 or wave.shape != x.shape:
            raise ValueError("Expected aligned stereo audio")
        if wave.dtype.kind != "f" or not np.isfinite(wave).all():
            raise ValueError("Expected finite floating point samples")
    out = raw.copy()
    edits, segments = _timing(cues, len(x))
    report = dict(
        frames=len(x),
        sample_rate=SR,
        segments=segments,
        applied=0,
        changed=False,
        reason="no_replaced_windows",
        details={},
    )
    if not any(c["status"] == "replaced" for c in edits):
        return out, report
    proposal = None
    detail = dict(reason="short_context")
    with np.errstate(over="raise", divide="raise", invalid="raise"):
        if len(x) >= round(1.2 * SR):
            try:
                xf, qf, base = (z.astype(np.float32, copy=False) for z in (x, q, raw))
                proposal, detail = _candidate(xf, qf, base, edits)
            except ArithmeticError:
                detail = dict(reason="numerical_error")
    report["details"] = detail
    for entry in segments:
        if entry["reason"] != "pending":
            continue
        idx = entry["index"]
        if proposal is None:
            entry["reason"] = detail["reason"]
            continue
        if idx not in detail["actual"]:
            if idx not in detail["eligible"]:
                entry["reason"] = "missing_context_on_one_side"
            elif any(d["index"] == idx and d["active"] for d in detail["local"]):
                entry["reason"] = "no_significant_loss"
            else:
                entry["reason"] = "uncertain_local_voice"
            continue
        sl = slice(entry["start_frame"], entry["end_frame"])
        y = proposal[sl]
        if not np.isfinite(y).all() or np.max(abs(y)) > 0.968:
            entry["reason"] = "insufficient_headroom"
            continue
        y = y.astype(out.dtype, copy=False)
        if new is not None and np.max(abs(y.astype(np.float64) + new[sl])) > 0.968:
            entry["reason"] = "insufficient_headroom"
            continue
        if np.array_equal(y, raw[sl]):
            entry["reason"] = "unchanged"
            continue
        out[sl] = y
        entry.update(reason="active", changed=True)
        report["applied"] += 1
    report["changed"] = bool(report["applied"])
    report["reason"] = (
        "active"
        if report["changed"]
        else (
            detail["reason"]
            if proposal is None
            else next(r["reason"] for r in segments if r["index"] in detail["actual"])
        )
    )
    return out, report
