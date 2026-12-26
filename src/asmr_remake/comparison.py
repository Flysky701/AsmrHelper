"""Pair two local replacement reports by ID and verify the delivered WAV files.

This is an engineering audit. Listening scores are intentionally out of scope.
PCM means interleaved little-endian float32, the same convention as common.pcm_sha.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import math
from pathlib import Path

import numpy as np
import soundfile as sf

from .common import digest, load, pcm_sha, sha, write

_STATES = {
    "complete": "完整",
    "review": "待复核",
    "partial": "部分完成",
    "no_speech": "无语音",
    "failed": "失败",
}
_FIELDS = {
    "source_text": "原文",
    "translation": "译文",
    "window": "起止时间",
    "chosen": "候选编号",
    "status": "片段状态",
}


def _ratio(count: int, total: int) -> dict:
    return {"count": count, "total": total, "rate": count / total if total else None}


def _seconds(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _times(record: dict) -> dict:
    return {
        k: v
        for k, v in record.items()
        if k.endswith(("_seconds", "_s", "_at"))
        or k in ("seconds", "timings", "timing", "jobs", "events", "started", "finished")
    }


def _db(mean_square: float):
    # Exact silence is marked separately and represented by null in finite JSON.
    return 10 * math.log10(mean_square) if mean_square > 0 else None


def _output(root: Path, row: dict, issues: list[str]):
    rel = row.get("output")
    result = {"path": rel, "valid": False}
    if not rel:
        issues.append("未提供产物")
        return result, None
    try:
        path = Path(rel)
        if path.is_absolute() or path.drive or not (root / path).resolve().is_relative_to(root):
            issues.append("产物路径超出报告目录")
            return result, None
        path = (root / path).resolve()
        if not path.is_file():
            issues.append("产物文件缺失")
            return result, None
        before = path.stat()
        result["sha256"] = sha(path)
        if row.get("output_sha256") and result["sha256"] != row["output_sha256"]:
            issues.append("文件 SHA-256 与报告不符")
        if result["sha256"] == row.get("input_sha256"):
            result["identical_input_file"] = True
            if row.get("status") == "complete":
                issues.append("产物与输入文件完全相同")
        info = sf.info(path)
        samples, sr = sf.read(path, dtype="float32", always_2d=True)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns, before.st_ino) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ino,
        ):
            issues.append("核验期间产物发生变化")
            return result, None
        result["_identity"] = (after.st_dev, after.st_ino) if after.st_ino else path
        if not len(samples) or not np.isfinite(samples).all():
            issues.append("音频为空或含非有限样本")
            return result, None
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        issues.append(f"无法读取产物（{type(exc).__name__}）")
        return result, None
    samples = np.ascontiguousarray(samples, dtype="<f4")
    result.update(
        bytes=after.st_size,
        format=info.format,
        subtype=info.subtype,
        sample_rate=sr,
        frames=len(samples),
        channels=samples.shape[1],
        duration_seconds=len(samples) / sr,
        pcm_bytes=samples.nbytes,
        pcm_sha256=pcm_sha(samples),
        rms_dbfs=_db(float(np.mean(np.square(samples, dtype=np.float64)))),
    )
    if not row.get("pcm_sha256"):
        issues.append("报告缺少 PCM 哈希")
    elif result["pcm_sha256"] != row["pcm_sha256"]:
        issues.append("PCM 哈希与报告不符")
    result["valid"] = not issues
    return result, samples


def _inspect(root: Path, rows: list[dict]):
    """Read duplicate rows too. Never choose an arbitrary output for duplicate IDs."""
    entries = []
    waveform = None
    for row in rows:
        problems = []
        output, samples = _output(root, row, problems)
        if row.get("status") not in _STATES:
            problems.append("未知任务状态")
        if not row.get("input_sha256"):
            problems.append("缺少输入哈希")
        if _seconds(row.get("seconds")) is None:
            problems.append("缺少有效处理耗时")
        cues = row.get("cues", [])
        if not isinstance(cues, list) or any(not isinstance(cue, dict) for cue in cues):
            problems.append("台词列表格式异常")
            cues = []
        reasons = row.get("reasons", [])
        if not isinstance(reasons, list):
            reasons = [reasons]
        entries.append(
            {
                "status": row.get("status"),
                "language": row.get("language"),
                "reasons": reasons,
                "seconds": _seconds(row.get("seconds")),
                "timing": _times(row),
                "input_sha256": row.get("input_sha256"),
                "reported_pcm_sha256": row.get("pcm_sha256"),
                "reported_output_sha256": row.get("output_sha256"),
                "output": output,
                "issues": problems,
                "cues": [
                    {
                        k: cue.get(k)
                        for k in (
                            "source_text",
                            "translation",
                            "chosen",
                            "start",
                            "end",
                            "status",
                            "reason",
                        )
                    }
                    for cue in cues
                ],
            }
        )
        if len(rows) == 1:
            waveform = samples
    return entries, waveform


def _audio_diff(a: dict, b: dict, x, y, issues: list[str]) -> dict:
    left, right = a["output"], b["output"]
    result = {"file_equal": None, "pcm_bytes_equal": None, "aligned": False}
    if left.get("sha256") and right.get("sha256"):
        result["file_equal"] = left["sha256"] == right["sha256"]
    if x is None or y is None:
        return result
    result["pcm_bytes_equal"] = left["pcm_sha256"] == right["pcm_sha256"]
    if x.shape != y.shape or left["sample_rate"] != right["sample_rate"]:
        issues.append("采样率、声道数或帧数不一致")
        return result
    diff = np.subtract(y, x, dtype=np.float64)
    sq = float(np.sum(diff * diff))
    level_a, level_b = left["rms_dbfs"], right["rms_dbfs"]
    changed = int(np.count_nonzero(x.view(np.uint8) != y.view(np.uint8)))
    result.update(
        aligned=True,
        pcm_bytes_equal=changed == 0,
        differing_pcm_bytes=changed,
        total_pcm_bytes=x.nbytes,
        samples=x.size,
        sum_squared_error=sq,
        max_abs_diff=float(np.max(np.abs(diff))),
        rms_diff_dbfs=_db(sq / x.size),
        difference_silent=sq == 0,
        level_delta_db=(level_b - level_a) if None not in (level_a, level_b) else None,
    )
    return result


def _field(cue: dict, name: str):
    if name == "window":
        start, end = _seconds(cue.get("start")), _seconds(cue.get("end"))
        return (start, end) if start is not None and end is not None and end > start else None
    value = cue.get(name)
    return value if isinstance(value, str) and value.strip() else None


def _cue_diff(a: list[dict], b: list[dict]) -> dict:
    """Use ordinal positions. A missing cue cannot silently drop out of a comparison."""
    counts = {field: [0, 0] for field in _FIELDS}
    changes = []
    for i in range(max(len(a), len(b))):
        first = a[i] if i < len(a) else {}
        second = b[i] if i < len(b) else {}
        different = []
        for name, counts_pair in counts.items():
            x, y = _field(first, name), _field(second, name)
            if x is None and y is None:
                continue
            counts_pair[1] += 1
            if x == y:
                counts_pair[0] += 1
            else:
                different.append(name)
        if different or i >= len(a) or i >= len(b):
            changes.append({"index": i + 1, "fields": different})
    return {"agreement": {k: _ratio(*v) for k, v in counts.items()}, "changes": changes}


def _read(path: Path):
    data = load(path)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError(f"Missing items array in {path.name}")
    index = defaultdict(list)
    for i, row in enumerate(data["items"], 1):
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise ValueError(f"Missing item id in {path} row {i}")
        index[row["id"]].append(row)
    return data, index


def _run_summary(path: Path, data: dict, groups: dict, side: str, items: list[dict]) -> dict:
    seconds = [_seconds(row.get("seconds")) for row in data["items"]]
    present = [v for v in seconds if v is not None]
    complete = [
        it[side][0] for it in items if len(it[side]) == 1 and it[side][0]["status"] == "complete"
    ]
    valid = sum(bool(row["input_sha256"]) and row["output"]["valid"] for row in complete)
    return {
        "report": str(path),
        "report_sha256": sha(path),
        "fingerprint": data.get("fingerprint"),
        "config": data.get("config"),
        "rows": len(data["items"]),
        "unique_ids": len(groups),
        "duplicates": [name for name, group in groups.items() if len(group) > 1],
        "missing_ids": [it["id"] for it in items if not it[side]],
        "status_counts": dict(Counter(row.get("status", "unknown") for row in data["items"])),
        "reported_complete": _ratio(len(complete), len(items)),
        "engineering_complete": _ratio(valid, len(items)),
        "seconds": _seconds(data.get("seconds")),
        "timing": _times(data),
        "timed_items": len(present),
        "sum_item_seconds": sum(present) if present else None,
    }


def _pair(name: str, paths: dict, groups: dict) -> dict:
    entry = {
        "id": name,
        "issues": [],
        "same_input": False,
        "audio": {},
        "cues": {},
        "status_equal": None,
        "seconds_delta": None,
    }
    waves = {}
    for side in ("a", "b"):
        rows = groups[side].get(name, [])
        entries, waves[side] = _inspect(paths[side].parent, rows)
        entry[side] = entries
        if not rows:
            entry["issues"].append(side.upper() + " 缺少样本")
        if len(rows) > 1:
            entry["issues"].append(side.upper() + " 编号重复")
        for index, part in enumerate(entries, 1):
            for text in part["issues"]:
                prefix = side.upper() + (str(index) if len(rows) > 1 else "")
                entry["issues"].append(f"{prefix} {text}")
    if len(entry["a"]) != 1 or len(entry["b"]) != 1:
        return entry
    a, b = entry["a"][0], entry["b"][0]
    entry["status_equal"] = a["status"] == b["status"]
    if not entry["status_equal"]:
        entry["issues"].append("任务状态不同")
    if None not in (a["seconds"], b["seconds"]):
        entry["seconds_delta"] = b["seconds"] - a["seconds"]
    if not a["input_sha256"] or a["input_sha256"] != b["input_sha256"]:
        entry["issues"].append("输入哈希不一致或缺失")
    elif not a["language"] or a["language"] != b["language"]:
        entry["issues"].append("输入语言不一致或缺失")
    else:
        entry["same_input"] = True
    entry["audio"] = _audio_diff(a, b, waves["a"], waves["b"], entry["issues"])
    entry["cues"] = _cue_diff(a["cues"], b["cues"])
    return entry


def _shared_outputs(items: list[dict]) -> int:
    """Different reports pointing at the same WAV cannot prove an independent rerun."""
    files = defaultdict(list)
    for item in items:
        for side in ("a", "b"):
            for row in item[side]:
                identity = row["output"].pop("_identity", None)
                if identity is not None:
                    files[identity].append((side, item))
    shared = 0
    for refs in files.values():
        if len({(side, it["id"]) for side, it in refs}) < 2:
            continue
        shared += 1
        for side, it in refs:
            it["issues"].append(side.upper() + " 与其他记录指向同一文件")
            it["shared_output"] = True
    return shared


def _summary(items: list[dict], runs: dict) -> dict:
    # Side-by-side diagnostics remain available for mismatched input hashes, but
    # aggregate agreement must not include unrelated recordings.
    pairs = [it for it in items if it["same_input"]]
    aligned = [it["audio"] for it in pairs if it["audio"].get("aligned")]
    verified = [
        it
        for it in pairs
        if it["audio"].get("aligned")
        and not it.get("shared_output")
        and all(it[side][0]["output"]["valid"] for side in ("a", "b"))
    ]
    metrics = {}
    for key in ("status_equal", "file_equal", "pcm_bytes_equal"):
        if key == "status_equal":
            flags = [it[key] for it in pairs]
        elif key == "file_equal":
            flags = [it["audio"][key] for it in pairs if it["audio"][key] is not None]
        else:
            flags = [d[key] for d in aligned]
        metrics[key] = _ratio(sum(flags), len(flags))
    for field in _FIELDS:
        values = [it["cues"]["agreement"][field] for it in pairs]
        metrics[field] = _ratio(sum(v["count"] for v in values), sum(v["total"] for v in values))
    count = sum(d["samples"] for d in aligned)
    sq = sum(d["sum_squared_error"] for d in aligned)
    ta, tb = runs["a"]["seconds"], runs["b"]["seconds"]
    return {
        "union_ids": len(items),
        "same_input_pairs": len(pairs),
        "aligned_audio_pairs": len(aligned),
        "verified_audio_pairs": len(verified),
        "verified_pcm_equal": _ratio(
            sum(it["audio"]["pcm_bytes_equal"] for it in verified), len(verified)
        ),
        "items_with_issues": sum(bool(it["issues"]) for it in items),
        "agreement": metrics,
        "max_abs_diff": max((d["max_abs_diff"] for d in aligned), default=None),
        "rms_diff_dbfs": _db(sq / count) if count else None,
        "difference_silent": sq == 0 if count else None,
        "seconds_delta": tb - ta if ta is not None and tb is not None else None,
    }


def _text(value) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ").replace("<", "&lt;")


def _num(value):
    return "—" if value is None else f"{value:.3f}"


def _fraction(metric):
    return (
        f"{metric['count']}/{metric['total']}（{100 * metric['rate']:.1f}%）"
        if metric["total"]
        else "无可比项"
    )


def _level(metric):
    return "−∞" if metric.get("difference_silent") else _num(metric.get("rms_diff_dbfs"))


def _markdown(report: dict) -> str:
    summary = report["summary"]
    a, b = report["runs"]["a"], report["runs"]["b"]
    total = summary["union_ids"]
    lines = [
        "# 自动语言替换复跑核对",
        "",
        f"两次共 {total} 个不同编号，{summary['same_input_pairs']} 个编号能按同一输入比较。"
        f"有 {summary['aligned_audio_pairs']} 对产物可逐样本对齐，"
        f"其中 {summary['verified_audio_pairs']} 对有独立文件且通过报告哈希校验。",
        "",
        "工程完成率按两次编号的并集计算。每个编号在单次运行中只能出现一次，"
        "状态须为 complete，且产物可读、PCM 哈希相符，文件与输入不同。"
        "听感质量另由盲听评价。",
        "",
    ]
    if report["issues"]:
        lines += ["**需核查运行差异**", ""] + ["- " + msg for msg in report["issues"]] + [""]
    lines += ["## 完成情况与耗时", "", "| 指标 | 首次 A | 复跑 B |", "|---|---:|---:|"]
    for key, title in (("rows", "报告行数"), ("unique_ids", "不同编号")):
        lines.append(f"| {title} | {a[key]} | {b[key]} |")
    for key, title in _STATES.items():
        lines.append(
            f"| {title}行数 | {a['status_counts'].get(key, 0)} | {b['status_counts'].get(key, 0)} |"
        )
    for key, title in (("missing_ids", "缺失编号"), ("duplicates", "重复编号")):
        lines.append(f"| {title} | {len(a[key])} | {len(b[key])} |")
    lines.extend(
        [
            f"| 报告完整率 | {_fraction(a['reported_complete'])} | {_fraction(b['reported_complete'])} |",
            f"| 工程完成率 | {_fraction(a['engineering_complete'])} | {_fraction(b['engineering_complete'])} |",
            f"| 运行总耗时（秒） | {_num(a['seconds'])} | {_num(b['seconds'])} |",
            f"| 单项耗时合计（秒） | {_num(a['sum_item_seconds'])} | {_num(b['sum_item_seconds'])} |",
            f"| 提供单项耗时的行数 | {a['timed_items']} | {b['timed_items']} |",
            "",
            "单项耗时可能包含重叠时间，运行总耗时以原报告为准。",
            "",
            "## 一致率和音频差异",
            "",
            "仅比较编号唯一、输入哈希和语言相同的记录。台词按原顺序对齐，"
            "任一侧有有效值就纳入该项分母，双方都缺失则跳过。"
            "文件和波形比较以磁盘实物为准，哈希异常在下表逐条标出。",
            "",
            "| 项目 | 一致 / 可比 |",
            "|---|---:|",
        ]
    )
    names = {
        "status_equal": "任务状态",
        "file_equal": "输出文件 SHA-256",
        "pcm_bytes_equal": "对齐后 PCM 字节",
        **_FIELDS,
    }
    for key, title in names.items():
        lines.append(f"| {title} | {_fraction(summary['agreement'][key])} |")
    peak = summary["max_abs_diff"]
    peak_text = f"{peak:.8g}" if peak is not None else "—"
    lines.extend(
        [
            f"| 已验哈希的对齐 PCM | {_fraction(summary['verified_pcm_equal'])} |",
            "",
            f"最大绝对差为 {peak_text}，所有对齐采样点的差值 RMS 为 {_level(summary)} dBFS。"
            "差值为零记为 −∞，无法计算记为 —。明细 JSON 另含两次各自的 RMS 和电平差。",
            "",
            "## 全部样本",
            "",
            "| 编号 | 语言 | A 状态 | B 状态 | A 秒 | B 秒 | PCM | 最大绝对差 | 差值 RMS（dBFS） | 需核查内容 |",
            "|---|---|---|---|---:|---:|---|---:|---:|---|",
        ]
    )
    for item in report["items"]:
        audio = item["audio"]

        def side_values(side, key, fn=str, rows=item):
            return " / ".join(fn(r[key]) for r in rows[side]) or "—"

        notes = list(item["issues"])
        for side in ("a", "b"):
            for row in item[side]:
                why = list(row["reasons"]) + [c["reason"] for c in row["cues"] if c["reason"]]
                notes.extend(f"{side.upper()} {reason}" for reason in dict.fromkeys(map(str, why)))
        for change in item["cues"].get("changes", []):
            fields = "、".join(_FIELDS[k] for k in change["fields"]) or "数量"
            notes.append(f"第 {change['index']} 段{fields}不同")
        peak = audio.get("max_abs_diff")
        pcm = "—" if not audio.get("aligned") else ("相同" if audio["pcm_bytes_equal"] else "不同")
        lang = sorted({str(r["language"]) for side in ("a", "b") for r in item[side]})
        columns = [
            item["id"],
            " / ".join(lang),
            side_values("a", "status"),
            side_values("b", "status"),
            side_values("a", "seconds", _num),
            side_values("b", "seconds", _num),
            pcm,
            f"{peak:.8g}" if peak is not None else "—",
            _level(audio),
            "。".join(notes) or "—",
        ]
        lines.append("| " + " | ".join(map(_text, columns)) + " |")
    return "\n".join(lines) + "\n"


def compare_runs(a: Path, b: Path, out: Path) -> dict:
    """Write comparison.json and comparison.md. Never silently pair duplicate IDs."""
    paths = {"a": a.resolve(), "b": b.resolve()}
    data, groups = {}, {}
    source_hashes = {side: sha(path) for side, path in paths.items()}
    for side, path in paths.items():
        data[side], groups[side] = _read(path)
    names = list(dict.fromkeys([*groups["a"], *groups["b"]]))
    items = [_pair(name, paths, groups) for name in names]
    runs = {k: _run_summary(paths[k], data[k], groups[k], k, items) for k in paths}
    if any(run["report_sha256"] != source_hashes[k] for k, run in runs.items()):
        raise RuntimeError("A source report changed during comparison")
    issues = []
    shared = _shared_outputs(items)
    if shared:
        issues.append(f"{shared} 个产物文件被多个编号或两次报告共同引用，不能确认独立复跑。")
    if paths["a"] == paths["b"]:
        issues.append("两次指向同一报告，无法证明独立复跑。")
    if not runs["a"]["fingerprint"] or runs["a"]["fingerprint"] != runs["b"]["fingerprint"]:
        issues.append("流程指纹不同或缺失。")
    if not isinstance(runs["a"]["config"], dict) or digest(runs["a"]["config"]) != digest(
        runs["b"]["config"]
    ):
        issues.append("配置不同或缺失。")
    if not items:
        issues.append("两次报告均无样本。")
    if groups["a"].keys() != groups["b"].keys():
        issues.append("两次样本编号集合不同。")
    if any(run["duplicates"] for run in runs.values()):
        issues.append("发现重复编号，保留所有行，重复项不进行配对。")
    if any(len(it["a"]) == len(it["b"]) == 1 and not it["same_input"] for it in items):
        issues.append("部分同名样本的输入哈希或语言冲突。")
    if any(run["seconds"] is None for run in runs.values()):
        issues.append("运行总耗时缺失或无效。")
    if any(
        row["status"] == "complete" and not row["output"]["valid"]
        for it in items
        for side in paths
        for row in it[side]
    ):
        issues.append("部分标为完整的产物未通过核验，请检查逐项明细。")
    result = {
        "schema": 1,
        "issues": issues,
        "runs": runs,
        "summary": _summary(items, runs),
        "items": items,
    }
    result["summary"]["comparable_runs"] = not issues
    result["summary"]["all_outputs_verified"] = bool(items) and result["summary"][
        "verified_audio_pairs"
    ] == len(items)
    out.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out / "comparison.json", out / "comparison.md"
    if any(target.resolve() in paths.values() for target in (json_path, md_path)):
        raise ValueError("Output must not overwrite a source report")
    markdown = _markdown(result)
    write(json_path, result)
    md_path.write_text(markdown, encoding="utf-8", newline="\n")
    return result
