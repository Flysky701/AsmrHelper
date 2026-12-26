"""Controlled stereo bed audit using archived development clips only.

Preparation and scoring run locally on the CPU. The explicit isolate stage is
the only operation that queues the regular GPU worker. All outputs are separate
from replacement runs and never enter the production pipeline.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
for name in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "BLIS_NUM_THREADS",
):
    os.environ[name] = "1"

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402

from src.asmr_remake.common import SR, digest, load, pcm_sha, save_audio, sha, write  # noqa: E402
from src.asmr_remake.spatial import render_replacement  # noqa: E402

DEV = ROOT / ".tmp" / "asmr-bench"
OUT = DEV / "bleedaudit"
FRAMES = round(3.5 * SR)
PADDING = round(0.16 * SR)
WINDOW = slice(PADDING, FRAMES - PADDING)
RATIOS = (0, 12)
SEED = 197
VERSION = "bleed-v1"
MODES = ("oracle", "linear", "mixed")


@dataclass(frozen=True)
class Cut:
    name: str
    key: str
    start: float
    end: float
    note: str


# Human speech clips chosen from already used assets, with silent margins.
VOICES = (
    Cut("start", "d-dual", 0.38, 1.87, "左侧短句"),
    Cut("relax", "d-dual", 12.67, 14.99, "右侧长句"),
    Cut("soft", "dev-whisper", 0.66, 3.50, "左侧轻声"),
)
BEDS = (
    Cut("air", "dev-air", 0, 3.5, "实录近耳呼吸"),
    Cut("tap", "d-english", 0.7, 4.2, "实录快速轻叩"),
    Cut("rub", "d-motion", 10.4, 13.9, "实录低频揉擦"),
    Cut("hiss", "neg-swoosh", 0.5, 4, "合成宽带轻刷"),
    Cut("click", "neg-taps", 0.5, 4, "合成衰减敲击"),
    Cut("combo", "neg-close", 0.5, 4, "合成轻刷叠敲击"),
)


def read_audio(path, start=0, end=None):
    y, sr = sf.read(path, start=start, stop=end, always_2d=True, dtype="float32")
    if (
        sr != SR
        or y.shape[1] != 2
        or (end is not None and len(y) != end - start)
        or not np.isfinite(y).all()
    ):
        raise ValueError(f"Expected exact 48 kHz stereo data in {path}")
    return y


def cuts():
    paths = {}
    needed = {c.key for c in (*VOICES, *BEDS)}
    for job in (DEV / "control1/jobs/isolate.json", DEV / "probe/jobs/voice.json"):
        for t in load(job)["tasks"]:
            if t["key"] in needed:
                paths[t["key"]] = t
    if set(paths) != needed:
        raise ValueError("One or more archived development guides are missing")
    metadata = {}
    signals = {}
    for cut in (*VOICES, *BEDS):
        item = paths[cut.key]
        source = Path(item["source"]).resolve()
        guide = Path(item["output"]).resolve()
        if guide.parent not in {(DEV / "probe").resolve(), (DEV / "control1/guides").resolve()}:
            raise ValueError("Unexpected guide directory")
        if source.name not in {
            "instruct.wav",
            "whisper.wav",
            "air.wav",
            "tap-english.wav",
            "00-original-24.wav",
            "swoosh.wav",
            "taps.wav",
            "close.wav",
        }:
            raise ValueError("Unexpected development input")
        record = load(Path(item["record"]))
        if record["status"] != "ok" or record["result"].get("guide_pcm") != pcm_sha(
            read_audio(guide)
        ):
            raise ValueError(f"Archived guide signature mismatch: {cut.name}")
        if item.get("source_hash") and item["source_hash"] != sha(source):
            raise ValueError(f"Archived source signature mismatch: {cut.name}")
        i, j = round(cut.start * SR), round(cut.end * SR)
        x, q = (read_audio(f, i, j).astype("float64") for f in (source, guide))
        if cut in VOICES:
            n = round(0.008 * SR)
            ramp = np.sin(np.linspace(0, np.pi / 2, n)) ** 2
            offset = (FRAMES - len(x)) // 2
            if offset < PADDING:
                raise ValueError("Voice exceeds edit window")
            for a in (x, q):
                a[:n] *= ramp[:, None]
                a[-n:] *= ramp[::-1, None]
            x, q = (np.pad(a, ((offset, FRAMES - offset - len(a)), (0, 0))) for a in (x, q))
        elif len(x) != FRAMES:
            raise ValueError("Trigger must span the entire mix")
        metadata[cut.name] = {
            **cut.__dict__,
            "source": str(source),
            "guide": str(guide),
            "source_sha256": sha(source),
            "guide_sha256": sha(guide),
        }
        signals[cut.name] = (x, q)
    return metadata, signals


def rms(x):
    return float(np.sqrt(np.mean(np.asarray(x, dtype=float) ** 2)))


def blend(voice, bed, ratio):
    """Return the exact two known components and a linear-guide approximation."""
    v, qv = voice
    b, qb = bed
    if any(x.shape != (FRAMES, 2) or not np.isfinite(x).all() for x in (v, qv, b, qb)):
        raise ValueError("Invalid component")
    if min(rms(v[WINDOW]), rms(b[WINDOW])) < 1e-10:
        raise ValueError("Expected two active components")
    k = 10 ** (-34 / 20) / rms(v[WINDOW])
    m = 10 ** ((-34 - ratio) / 20) / rms(b[WINDOW])
    headroom = min(1, 0.80 / np.max(np.abs(v * k + b * m)))
    k *= headroom
    m *= headroom
    clean = (v * k).astype("float32")
    trigger = (b * m).astype("float32")
    mix = clean + trigger
    linear = (k * qv + m * qb).astype("float32")
    return mix, clean, trigger, linear, dict(voice_gain=k, trigger_gain=m, scale=headroom)


def build(prepare=False):
    cuts_meta, signals = cuts()
    rows = []
    pairs = {}
    for v in VOICES:
        for b in BEDS:
            for ratio in RATIOS:
                key = f"{v.name}-{b.name}-p{ratio:02}"
                mix, clean, trigger, linear, levels = blend(signals[v.name], signals[b.name], ratio)
                path = OUT / "inputs" / (key + ".wav")
                if prepare and not path.exists():
                    save_audio(path, mix)
                if not path.is_file() or not np.array_equal(read_audio(path), mix):
                    raise ValueError(f"Input is missing or changed: {key}")
                rows.append(
                    dict(
                        id=key,
                        voice=v.name,
                        trigger=b.name,
                        ratio_db=ratio,
                        path=str(path.relative_to(OUT)),
                        language="ja",
                        sha256=sha(path),
                        output=f"guides/{key}.wav",
                        voice_pcm=pcm_sha(clean),
                        trigger_pcm=pcm_sha(trigger),
                        linear_pcm=pcm_sha(linear),
                        **levels,
                    )
                )
                pairs[key] = (mix, clean, trigger, linear)
    plan = dict(
        version=VERSION,
        seed=SEED,
        sample_rate=SR,
        frames=FRAMES,
        window=[WINDOW.start, WINDOW.stop],
        cuts=cuts_meta,
        items=rows,
    )
    if len(rows) != len(pairs) or len(rows) != len(VOICES) * len(BEDS) * len(RATIOS):
        raise ValueError("Incomplete factorial design")
    manifest = OUT / "manifest.json"
    if prepare and not manifest.exists():
        write(manifest, plan)
    if load(manifest) != plan:
        raise ValueError("Development manifest differs from archived components")
    print(
        f"Verified {len(rows)} mixes, {len(rows) * FRAMES / SR:g} s, plan {digest(plan)}",
        flush=True,
    )
    return plan, pairs


def isolate(plan):
    from src.asmr_remake.runtime import Jobs

    jobs = Jobs(OUT, {"seed": SEED, "device": "cuda"}, VERSION + "-" + digest(plan))
    tasks = [
        dict(
            key=row["id"],
            source_hash=row["sha256"],
            source=str(OUT / row["path"]),
            output=str(OUT / row["output"]),
        )
        for row in plan["items"]
    ]
    results = jobs.run("isolate", "isolate", tasks)
    failed = [
        key for key in (t["key"] for t in tasks) if results.get(key, {}).get("status") != "ok"
    ]
    if failed:
        raise RuntimeError(f"Failed development guides: {failed}")


def db_ratio(num, den):
    """Power ratio with a symmetric 120 dB reporting floor and ceiling."""
    if den <= 1e-24:
        raise ValueError("Ratio denominator is unidentifiable")
    return float(10 * np.log10(np.clip(num / den, 1e-12, 1e12)))


def projection(v, b, err):
    """20 ms per-ear partial regression on the two known source waveforms.

    A coefficient for v uses v with b projected out, and vice versa. This
    avoids assigning the known other signal's energy to that coefficient.
    The estimates do not capture phase-shifted, filtered or nonlinear errors.
    """
    block = round(0.020 * SR)
    v, b, err = (x.reshape((-1, block, x.shape[1])) for x in (v, b, err))

    def power(x):
        return np.sum(x * x, axis=1)

    def dot(x, y):
        return np.sum(x * y, axis=1)

    def solve(a, d):
        return np.divide(a, d, out=np.zeros_like(d), where=d > 1e-18)

    v0 = v - solve(dot(v, b), power(b))[:, None, :] * b
    b0 = b - solve(dot(v, b), power(v))[:, None, :] * v
    vv, bb = power(v0), power(b0)
    av = solve(dot(err, v0), vv)
    ab = solve(dot(err, b0), bb)
    unexplained = err - av[:, None, :] * v - ab[:, None, :] * b
    return dict(
        voice_leak_db=db_ratio(np.sum(av**2 * vv), np.sum(vv)),
        trigger_gain_db=db_ratio(np.sum((1 + ab) ** 2 * bb), np.sum(bb)),
        trigger_change_db=db_ratio(np.sum(ab**2 * bb), np.sum(bb)),
        unassigned_error_db=db_ratio(np.sum(unexplained**2), np.sum(b**2)),
        voice_identifiable_fraction=float(vv.sum() / power(v).sum()),
        trigger_identifiable_fraction=float(bb.sum() / power(b).sum()),
    )


def metrics(retained, clean, trigger):
    y, v, b = (np.asarray(x[WINDOW], dtype="float64") for x in (retained, clean, trigger))
    if any(
        x.shape != (WINDOW.stop - WINDOW.start, 2) or not np.isfinite(x).all() for x in (y, v, b)
    ):
        raise ValueError("Bad evaluation input")
    err = y - b

    def ild(x):
        return db_ratio(np.sum(x[:, 0] ** 2), np.sum(x[:, 1] ** 2))

    def similarity(x):
        p = np.sum(x**2, axis=0)
        return float(np.sum(x[:, 0] * x[:, 1]) / max(np.sqrt(p.prod()), 1e-18))

    def ear_report(t):
        return {
            "bed_sdr_db": -db_ratio(np.sum(err[:, t] ** 2), np.sum(b[:, t] ** 2)),
            **projection(v[:, t], b[:, t], err[:, t]),
        }

    return {
        **ear_report(slice(None)),
        "left": ear_report(slice(0, 1)),
        "right": ear_report(slice(1, 2)),
        "error_peak": float(np.abs(err).max()),
        "raw_ild_delta_db": ild(y) - ild(b),
        "zero_lag_correlation_delta": similarity(y) - similarity(b),
    }


def calibrated_voice():
    # Nonzero placeholder activates the actual replacement path. Never assessed.
    t = np.arange(round(0.44 * SR)) / SR
    return (0.025 * np.sin(2 * np.pi * (205 * t + 55 * t**2)) * np.hanning(len(t))).astype(
        "float32"
    )


def render(mix, guide, payload=None):
    seg = {
        "start": WINDOW.start / SR,
        "end": WINDOW.stop / SR,
        "audio": calibrated_voice() if payload is None else payload,
    }
    out, bed, placed, info = render_replacement(mix, guide, SR, [seg])
    outer = np.ones(len(mix), dtype=bool)
    outer[WINDOW] = False
    if not all(np.array_equal(x[outer], mix[outer]) for x in (out, bed)) or np.any(placed[outer]):
        raise ValueError("Audio changed outside replacement window")
    if np.max(abs(out - bed - placed)) > 2e-6 or not np.isfinite(out).all():
        raise ValueError("Output not reconstructible")
    return bed


def get_guide(mode, row, pair):
    mix, v, b, linear = pair
    if mode == "oracle":
        return v
    if mode == "linear":
        return linear
    if mode != "mixed":
        raise ValueError(mode)
    record = load(OUT / "jobs" / "isolate" / (row["id"] + ".json"))
    path = OUT / row["output"]
    if record["status"] != "ok" or record["result"]["file_sha256"] != sha(path):
        raise ValueError(f"Missing or changed mixed guide: {row['id']}")
    guide = read_audio(path)
    if guide.shape != mix.shape or pcm_sha(guide) != record["result"]["guide_pcm"]:
        raise ValueError("Bad mixed guide")
    return guide


def score(plan, pairs, mode):
    import time

    start = time.monotonic()
    path = OUT / (mode + ".json")
    signature = dict(
        mode=mode,
        plan=digest(plan),
        spatial_sha256=sha(ROOT / "src/asmr_remake/spatial.py"),
        scoring_sha256=scoring_hash(),
        version=VERSION,
    )
    result = load(path) if path.exists() else {"signature": signature, "items": []}
    if result["signature"] != signature:
        raise ValueError(f"{mode} signature conflict. Keep previous runs separate.")
    for i, row in enumerate(plan["items"]):
        key = row["id"]
        pair = pairs[key]
        mix, v, b, linear = pair
        q = get_guide(mode, row, pair)
        if i < len(result["items"]):
            previous = result["items"][i]
            if previous["id"] != key or previous["guide_pcm"] != pcm_sha(q):
                raise ValueError("Scored guide differs from current guide")
            continue
        t0 = time.monotonic()
        retained = render(mix, q)
        untouched = np.array_equal(retained[: WINDOW.start], b[: WINDOW.start]) and np.array_equal(
            retained[WINDOW.stop :], b[WINDOW.stop :]
        )
        if i == 0:
            silent = render(mix, q, np.zeros(round(0.44 * SR), dtype="float32"))
            if not np.array_equal(silent, retained):
                raise AssertionError("Replacement payload affected retained bed")
            result["payload_invariance_checked"] = key
        raw = mix - q
        r = dict(
            id=key,
            mode=mode,
            voice=row["voice"],
            trigger=row["trigger"],
            ratio_db=row["ratio_db"],
            guide_pcm=pcm_sha(q),
            retained_pcm=pcm_sha(retained),
            outside_bit_exact=untouched,
            rendered=metrics(retained, v, b),
            direct=metrics(raw, v, b),
            seconds=time.monotonic() - t0,
        )
        result["items"].append(r)
        result["seconds"] = sum(x["seconds"] for x in result["items"])
        write(path, result)
        print(
            f"{i + 1:02}/{len(plan['items'])} {mode} {key} bed {r['rendered']['bed_sdr_db']:.2f} dB, voice {r['rendered']['voice_leak_db']:.2f} dB",
            flush=True,
        )
    print(f"{mode} finished in {time.monotonic() - start:.1f} s", flush=True)


def scoring_hash():
    import inspect

    return digest(
        [
            inspect.getsource(f)
            for f in (db_ratio, projection, metrics, calibrated_voice, render, get_guide, score)
        ]
    )


def check_results(plan, pairs, mode, recheck=False):
    result = load(OUT / (mode + ".json"))
    sig = result["signature"]
    if (
        sig["mode"] != mode
        or sig["plan"] != digest(plan)
        or sig["scoring_sha256"] != scoring_hash()
    ):
        raise ValueError("Wrong score metadata")
    if sig["spatial_sha256"] != sha(ROOT / "src/asmr_remake/spatial.py"):
        raise ValueError("Spatial implementation has changed")
    for r, spec in zip(result["items"], plan["items"], strict=True):
        key = spec["id"]
        if (
            any(r[k] != spec[k] for k in ("id", "voice", "trigger", "ratio_db"))
            or not r["outside_bit_exact"]
        ):
            raise ValueError(f"Misaligned row {key}")
        if pairs is not None:
            mix, v, b, _ = pairs[key]
            guide = get_guide(mode, spec, pairs[key])
            if pcm_sha(guide) != r["guide_pcm"]:
                raise ValueError(f"Unverified guide {key}")
            if recheck:
                actual = render(mix, guide)
                if pcm_sha(actual) != r["retained_pcm"] or metrics(actual, v, b) != r["rendered"]:
                    raise ValueError(f"Non-reproducible output: {key}")
                if metrics(mix - guide, v, b) != r["direct"]:
                    raise ValueError(f"Direct comparison mismatch: {key}")
    return result


def aggregate(rows, method="rendered"):
    def stats(values):
        return dict(median=float(np.median(values)), min=float(min(values)), max=float(max(values)))

    records = [r[method] for r in rows]
    result = {
        field: stats([m[field] for m in records])
        for field in (
            "bed_sdr_db",
            "voice_leak_db",
            "trigger_gain_db",
            "trigger_change_db",
            "unassigned_error_db",
            "voice_identifiable_fraction",
            "trigger_identifiable_fraction",
        )
    }
    result.update(
        n=len(rows),
        outside_exact=sum(r["outside_bit_exact"] for r in rows) if method == "rendered" else None,
        abs_ild_delta_db=stats([abs(m["raw_ild_delta_db"]) for m in records]),
        abs_corr_delta=stats([abs(m["zero_lag_correlation_delta"]) for m in records]),
        poorer_ear_sdr_db=stats(
            [min(m["left"]["bed_sdr_db"], m["right"]["bed_sdr_db"]) for m in records]
        ),
    )
    return result


def collect(plan):
    modes = {}
    for mode in MODES:
        if not (OUT / (mode + ".json")).exists():
            raise ValueError(f"Run --stage score --mode {mode} first")
        data = check_results(plan, None, mode)
        rows = data["items"]
        modes[mode] = dict(
            signature=data["signature"],
            seconds=data["seconds"],
            payload_invariance_checked=data["payload_invariance_checked"],
            all=aggregate(rows),
            direct=aggregate(rows, "direct"),
            by_trigger={
                b.name: aggregate([r for r in rows if r["trigger"] == b.name]) for b in BEDS
            },
            by_ratio={
                str(db): aggregate([r for r in rows if r["ratio_db"] == db]) for db in RATIOS
            },
            by_voice={v.name: aggregate([r for r in rows if r["voice"] == v.name]) for v in VOICES},
            improved_sdr_count=sum(
                r["rendered"]["bed_sdr_db"] > r["direct"]["bed_sdr_db"] for r in rows
            ),
            rows=rows,
        )
    for a, b, c in zip(*(modes[m]["rows"] for m in MODES), strict=True):
        if len({a["id"], b["id"], c["id"]}) != 1:
            raise ValueError("Conditions are not paired")
    return dict(
        version=VERSION,
        manifest_sha256=sha(OUT / "manifest.json"),
        probe_sha256=sha(Path(__file__)),
        modes=modes,
    )


def markdown(data):
    modes = data["modes"]
    mixed = modes["mixed"]
    q = mixed["all"]
    names = {"oracle": "已知人声", "linear": "旧分轨线性相加", "mixed": "新混音实际分离"}
    units = {c.name: c.note for c in (*VOICES, *BEDS)}

    def fmt(t, key):
        return f"{t[key]['median']:.2f}"

    def row(name, t):
        return (
            "|"
            + name
            + "|"
            + str(t["n"])
            + "|"
            + "|".join(
                fmt(t, k)
                for k in (
                    "bed_sdr_db",
                    "poorer_ear_sdr_db",
                    "voice_leak_db",
                    "trigger_gain_db",
                    "trigger_change_db",
                    "abs_ild_delta_db",
                    "abs_corr_delta",
                )
            )
            + "|"
        )

    table = [
        "|条件|条数|底层信误比|较差一耳|原声投影|触发音增益|触发音变化|左右差漂移|相关变化|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    worst = min(mixed["rows"], key=lambda r: r["rendered"]["bed_sdr_db"])
    loud = max(mixed["rows"], key=lambda r: r["rendered"]["voice_leak_db"])
    lines = [
        "# 双声道触发音保留核对",
        "",
        f"用开发录音构造 {q['n']} 个已知双声道分量的混音。对每个混音重跑正式人声分离后，"
        f"保留底层相对真实触发音的信误比中位数为 {fmt(q, 'bed_sdr_db')} dB，"
        f"较差一耳为 {fmt(q, 'poorer_ear_sdr_db')} dB。"
        f"原声在误差中的短时投影相对输入人声为 {fmt(q, 'voice_leak_db')} dB，"
        f"触发音投影增益为 {fmt(q, 'trigger_gain_db')} dB。"
        f"实际分离的 {q['outside_exact']}/{q['n']} 条在替换窗外逐样本保持原值。",
        "",
        f"对同一分离结果直接相减时，底层信误比中位数为 {fmt(mixed['direct'], 'bed_sdr_db')} dB。"
        f"加上当前空间渲染器后，逐条比较有 {mixed['improved_sdr_count']}/{q['n']} 条信误比提高。"
        f"总误差相对底层最大的样本是 {worst['id']}，信误比 {worst['rendered']['bed_sdr_db']:.2f} dB。"
        f"与输入人声最相关的残差出现在 {loud['id']}，短时投影 {loud['rendered']['voice_leak_db']:.2f} dB。",
        "",
        "这些量测只评价混入新配音之前的保留底层。严格可知的量是输出底层和已知触发音的逐样本差。"
        "短时投影可能漏掉相位变化、非线性伪影或滤波后仍能听清的字句，也会受短时相关性影响。"
        "它不能证明原语已经去净，不能单独判定可懂度、电音或最终成品听感。",
        "",
        "## 条件与中位数",
        "",
        "除最后一列的绝对相关系数变化外，表中均为 dB。同一行每列都按该行的混音分别取中位数。"
        "信误比越高越好，原声投影和触发音变化越低越好，触发音增益越接近零越好。",
        "",
        *table,
    ]
    for mode in MODES:
        lines.append(row(names[mode] + "，直接相减", modes[mode]["direct"]))
        lines.append(row(names[mode] + "，空间渲染", modes[mode]["all"]))
    lines += [
        "",
        "已知人声条件直接给出构造混音时使用的真实人声，用于单看渲染器本身。"
        "旧分轨条件把已存的两条独立分离结果以同样的增益相加，只能估计分离器满足线性时的表现。"
        "新混音实际分离条件才在叠加之后用现有隔离流程重新处理左右声道。直接相减与空间渲染的分离输入一致。",
        "",
        "## 实际分离与渲染的分组结果",
        "",
        *table,
    ]
    for key in ("by_trigger", "by_voice", "by_ratio"):
        for tag, t in mixed[key].items():
            lines.append(row(units.get(tag, f"人声高于触发音 {tag} dB"), t))
    lines += [
        "",
        "## 参考构造和量测边界",
        "",
        "三个日语片段来自旧开发录音，两段取自同一文件。单独核听没有辨出额外触发音，"
        "房间声和贴麦气息仍可能随人声进入清洁参考。另取已核听的实录呼吸、轻叩、揉擦，以及原开发对照的三条合成音。"
        "这三个短句、六条触发音和两档增益完全交叉，复用波形的 36 组不能当作独立作品，也不能外推到所有耳语、作者或多说话人重叠。",
        "",
        "每个双声道混音 3.5 秒，采样率 48 kHz。人声原声左右声道同步居中放入时间轴，首尾各做 8 ms 淡入淡出。"
        "替换时间窗为 0.16–3.34 秒。窗内双声道整体人声 RMS 目标为 −34 dBFS，触发音为 −34 或 −46 dBFS。"
        "若相加会超过峰值 0.8，两个分量等比降低。波形与增益都可由 manifest.json 中的来源、采样区间和哈希重建。",
        "",
        "render_replacement 使用固定的非零占位音激活替换路径。所有统计直接读取其返回的 bed，"
        "每类条件均重做第一条零占位音检查，确认返回的 bed 逐样本一致。直接相减只比较同一窗内的输入减去对应参考。",
        "",
        "总信误比取触发音能量与底层误差能量之比。每耳先各算一次，表格另列两耳中较差的一值。"
        "逐耳每 20 ms 对误差拟合人声和触发音两个原始波形。估计某一分量时先投影去掉另一分量。"
        "原声投影为人声系数的能量加权均方根相对原始人声的 dB，"
        "触发音变化为误差中触发音系数的同类量，触发音增益则在该系数上加 1 后计算。"
        "三者都用各自正交化后的分量能量加权，不能相加还原总误差。"
        "左右差漂移与相关变化取输出底层相对真值的双耳 RMS 电平差、零延迟归一化内积变化绝对值。"
        "这些空间指标会同时反映残留人声，未测量双耳时延或定位偏差。所有功率比的显示范围限于 ±120 dB。",
        "",
        "## 实际分离逐条结果",
        "",
        "|混音|直接相减信误比|渲染信误比|左耳|右耳|原声投影|触发音增益|触发音变化|左右差漂移|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in mixed["rows"]:
        z = r["rendered"]
        vals = [
            r["direct"]["bed_sdr_db"],
            z["bed_sdr_db"],
            z["left"]["bed_sdr_db"],
            z["right"]["bed_sdr_db"],
            z["voice_leak_db"],
            z["trigger_gain_db"],
            z["trigger_change_db"],
            abs(z["raw_ild_delta_db"]),
        ]
        lines.append("|" + r["id"] + "|" + "|".join(f"{v:.2f}" for v in vals) + "|")
    lines += [
        "",
        "## 复跑",
        "",
        "在项目根目录中执行。prepare 校验开发录音和固定混音。isolate 是唯一启动 GPU 的步骤，"
        "隔离结果完整且校验通过时复用已保存结果。verify 使用 CPU 重新渲染全部条件并核验逐样本哈希和报告。",
        "",
        "~~~powershell",
        r"$probe = 'scripts\asmr_bleed_probe.py'",
        *[
            r".venv\Scripts\python.exe -B -X utf8 $probe --stage " + command
            for command in (
                "prepare",
                "isolate",
                "score --mode oracle",
                "score --mode linear",
                "score --mode mixed",
                "report",
                "verify",
            )
        ],
        "~~~",
        "",
        "每条完整指标、左右声道、分离参考哈希和逐样本底层摘要存放在 report.json。输入混音和实际分离波形分别在 inputs 与 guides。",
        "",
    ]
    return "\n".join(lines)


def report(plan):
    data = collect(plan)
    write(OUT / "report.json", data)
    (OUT / "README.md").write_text(markdown(data), encoding="utf8")
    print("Report saved to", OUT / "README.md")


def verify(plan, pairs):
    data = collect(plan)
    if load(OUT / "report.json") != data or (OUT / "README.md").read_text(
        encoding="utf8"
    ) != markdown(data):
        raise ValueError("Report mismatch")
    for mode in MODES:
        check_results(plan, pairs, mode, True)
        print(f"Verified {len(pairs)} rendered beds and direct metrics for {mode}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stage", choices=("prepare", "isolate", "score", "report", "verify"), required=True
    )
    parser.add_argument("--mode", choices=MODES, default="mixed")
    args = parser.parse_args()
    plan, pairs = build(prepare=args.stage == "prepare")
    if args.stage == "isolate":
        isolate(plan)
    elif args.stage == "score":
        score(plan, pairs, args.mode)
    elif args.stage == "report":
        report(plan)
    elif args.stage == "verify":
        verify(plan, pairs)


if __name__ == "__main__":
    main()
