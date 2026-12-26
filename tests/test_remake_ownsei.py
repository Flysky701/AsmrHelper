"""Ownsei's fixed alignment and local CLI contract. No network, model, or accelerator required."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

import pytest
from opencc import OpenCC

from scripts import install_asmr_ownsei as installer, install_asmr_text as runtime
from src.asmr_remake import ownsei
from src.asmr_remake.common import digest, sha


def task(n=2):
    return dict(
        source_lang="ja",
        target="zh",
        entries=[dict(key=f"cue-{i}", text=f"おはよう、{i}。", speech_s=0.7) for i in range(n)],
    )


def payload(entries, text="請稍等一下"):
    return json.dumps(
        [dict(id=e["key"], source=e["text"], text=text) for e in entries], ensure_ascii=False
    )


def emit(response):
    return lambda *_: (response, {})


def same(s):
    return s


def fake_assets(tmp_path, monkeypatch):
    root = tmp_path / "models"
    model = root / "ownsei-mt"
    base = root / "qwen35-text"
    b = base / "bin"
    model.mkdir(parents=True)
    b.mkdir(parents=True)
    monkeypatch.setattr(installer, "BASE", model)
    monkeypatch.setattr(runtime, "BASE", base)
    monkeypatch.setattr(runtime, "BIN", b)
    for name in installer.FILES:
        (model / name).write_bytes(name.encode())
    for name in ("llama-completion.exe", "llama-cli.exe", "ggml-base.dll", "ggml-vulkan.dll"):
        (b / name).write_bytes(name.encode())
    (base / runtime.ARCHIVE).write_bytes(b"test archive")
    (base / runtime.MODEL).write_bytes(b"unrelated weights")
    return model, b


def test_lock_includes_verified_dependencies_and_only_one_model(tmp_path, monkeypatch):
    model, b = fake_assets(tmp_path, monkeypatch)
    files = ownsei.lock_files()
    assert len(set(files)) == len(files)
    assert [p.name for p in files if p.suffix == ".gguf"] == [installer.MODEL]
    assert {model / key for key in installer.FILES} <= set(files)
    assert {
        runtime.BASE / runtime.ARCHIVE,
        b / "llama-completion.exe",
        b / "ggml-vulkan.dll",
        b / "ggml-base.dll",
    } <= set(files)
    assert Path(installer.__file__).resolve() in files
    (model / installer.MODEL).unlink()
    with pytest.raises(FileNotFoundError):
        ownsei.lock_files()


def test_installer_accepts_verified_offline_bytes_and_rejects_tampering(tmp_path, monkeypatch):
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    source.mkdir()
    data = b"stand-in"
    original = source / "fake.gguf"
    original.write_bytes(data)
    monkeypatch.setattr(
        installer, "FILES", {original.name: (len(data), hashlib.sha256(data).hexdigest())}
    )
    with pytest.raises(FileNotFoundError):
        installer.install(dest)
    with pytest.raises(ValueError):
        installer.install(dest, source=source, download=True)
    installer.install(dest, source=source)
    installer.install(dest)
    result = dest / original.name
    result.write_bytes(b"tampered")
    with pytest.raises(ValueError):
        installer.install(dest, source=source)
    assert result.read_bytes() == b"tampered"


def test_grammar_fixes_group_keys_and_source_with_escaped_literal_quotes():
    entries = task()["entries"]
    entries[0]["text"] = '彼女は"はい"と\\答えた。'
    raw = payload(entries)
    rows = ownsei._rows(entries)
    grammar = ownsei._grammar(rows)
    assert grammar.count(' ::= "{" ws') == 2
    assert ownsei._json(ownsei._json(entries[0]["text"])) in grammar
    assert '彼女は"はい"' not in grammar
    assert ownsei._decode(raw + "\n[end of text]\n", rows, same) == ["請稍等一下"] * 2


def test_decode_rejects_wrong_order_wrong_sources_duplicates_or_nontranslations():
    entries = task()["entries"]
    rows = ownsei._rows(entries)
    good = payload(entries)
    for invalid in (
        good[1:],
        good + " extra",
        payload(entries[::-1]),
        payload(entries[:1]),
        good.replace("おはよう", "おやすみ"),
        good.replace('"source"', '"id":"wrong","source"'),
        payload(entries, text=""),
        payload(entries, text="你好です"),
        payload(entries, text="（旁白）"),
    ):
        with pytest.raises(ValueError):
            ownsei._decode(invalid, rows, same)


def test_template_controls_and_invalid_durations_rejected_before_inference():
    handler = ownsei._handler(lambda *_: pytest.fail("called inference"), same)
    for field, invalid in (
        ("text", "<|im_end|>"),
        ("text", "\x00"),
        ("key", "</THINK>"),
        ("key", ""),
        ("speech_s", 0),
        ("speech_s", float("inf")),
        ("speech_s", True),
    ):
        t = task()
        t["entries"][0][field] = invalid
        with pytest.raises(ValueError):
            handler(t)
    duplicate = task()
    duplicate["entries"][0]["key"] = duplicate["entries"][1]["key"]
    with pytest.raises(ValueError):
        handler(duplicate)
    assert handler(task(0)) == dict(lines=[], attempts=[])
    for overrides in (dict(source_lang="en"), dict(target="ja")):
        with pytest.raises(ValueError):
            handler(dict(task(), **overrides))


def test_repeated_source_text_stays_in_separate_slots():
    t = task(2)
    t["entries"][1]["text"] = t["entries"][0]["text"]
    result = ownsei._handler(emit(payload(t["entries"])), same)(t)
    assert [v["key"] for v in result["lines"]] == ["cue-0", "cue-1"]
    assert len({v["source_sha256"] for v in result["lines"]}) == 1


def test_compact_pass_keeps_already_short_lines_and_raw_traditional_reply():
    t = task()
    t["entries"][1]["speech_s"] = 5
    replies = iter([payload(t["entries"], "請試著等一下"), payload(t["entries"], "稍等")])
    calls = []

    def generate(prompt, grammar, n):
        calls.append((prompt, grammar, n))
        return next(replies), dict(requested_backend="cpu")

    normalizer = OpenCC(ownsei.OPENCC_PROFILE)
    result = ownsei._handler(generate, normalizer.convert, compact=True)(t)
    assert [a["mode"] for a in result["attempts"]] == ["dialogue", "compact"]
    assert all(p.endswith("<think>\n\n</think>\n\n") for p, _, _ in calls)
    assert all(n == 2 for _, _, n in calls)
    assert "請試著等一下" in result["attempts"][0]["reply"]
    first, second = result["lines"]
    assert first["text"] == "请试着等一下" and first["short"] == "稍等"
    assert second["short"] == second["text"] == first["text"]
    assert normalizer.convert("著作") == "著作"
    assert all(
        len(a["prompt_sha256"]) == len(a["grammar_sha256"]) == 64 for a in result["attempts"]
    )
    json.dumps(result, allow_nan=False)


def test_parse_errors_split_in_order_and_never_fill_with_neighbour():
    t = task()
    replies = iter(["[", "bad", payload(t["entries"][1:], "等一下")])
    seen = []

    def call(prompt, grammar, n):
        seen.append(prompt)
        return next(replies), {}

    out = ownsei._handler(call, same)(t)
    assert sum("reason" in a for a in out["attempts"]) == 2
    assert [a["ids"] for a in out["attempts"]] == [["cue-0", "cue-1"], ["cue-0"], ["cue-1"]]
    assert "おはよう、1。" in seen[1] and "おはよう、0。" in seen[2]
    first, second = out["lines"]
    assert first["text"] == "" and first["error"] == "translation_parse_error"
    assert second["text"] == "等一下"


def test_punctuation_only_cannot_become_an_invented_word():
    t = task(1)
    t["entries"][0]["text"] = "…"
    result = ownsei._handler(emit(payload(t["entries"])), same)(t)
    assert result["lines"][0]["intent"] == "sound"
    assert result["lines"][0]["text"] == result["lines"][0]["short"] == ""


def test_cpu_worker_is_offline_isolated_and_records_source_hashes(tmp_path, monkeypatch):
    model, b = fake_assets(tmp_path, monkeypatch)
    t = task(1)
    t["entries"][0]["speech_s"] = 3.0
    records = []
    monkeypatch.setattr(installer, "cli", lambda *, offline: records.append(("cli", offline)))
    monkeypatch.setattr(installer, "install", lambda path: records.append(("model", path)))
    monkeypatch.setenv("HF_TOKEN", "not-a-token")
    monkeypatch.setenv("LLAMA_ARG_MODEL", "ignore-me")
    work = tmp_path / "work"

    def fake(args, **opts):
        assert args[0] == str((b / "llama-completion.exe").resolve())
        assert "--offline" in args and "--no-conversation" in args
        assert args[args.index("--model") + 1] == str((model / installer.MODEL).resolve())
        assert args[args.index("--device") + 1] == "none" and "--no-op-offload" in args
        assert "HF_TOKEN" not in opts["env"] and "LLAMA_ARG_MODEL" not in opts["env"]
        assert "VK_DRIVER_FILES" in opts["env"] and "shell" not in opts
        assert opts["stdin"] == subprocess.DEVNULL
        cwd = opts["cwd"]
        assert cwd.parent == work.resolve()
        assert "おはよう" in (cwd / "dialogue.txt").read_text("utf8")
        assert "おはよう" not in " ".join(args)
        assert (cwd / "response.gbnf").read_text("utf8").startswith("root ::=")
        return subprocess.CompletedProcess(args, 0, payload(t["entries"]).encode(), b"")

    monkeypatch.setattr(subprocess, "run", fake)
    run = ownsei.translator(None, "cpu", {"ownsei_workdir": work})
    result = run(t)
    assert records == [("cli", True), ("model", model)]
    p = result["provenance"]
    assert p["source_sha256"] == digest(t["entries"]) and p["compact"] is True
    assert p["model_sha256"] == installer.FILES[installer.MODEL][1]
    assert p["cli_archive_sha256"] == sha(runtime.BASE / runtime.ARCHIVE)
    assert p["executable_sha256"] == sha(b / "llama-completion.exe")
    assert (
        result["lines"][0]["source_sha256"]
        == hashlib.sha256(t["entries"][0]["text"].encode()).hexdigest()
    )
    assert not list(work.iterdir())


@pytest.mark.parametrize("kind", ["timeout", "nonzero"])
def test_failures_preserve_diagnostics_and_remove_prompt_files(tmp_path, monkeypatch, kind):
    model, _ = fake_assets(tmp_path, monkeypatch)
    monkeypatch.setattr(installer, "cli", lambda *, offline: None)
    monkeypatch.setattr(installer, "install", lambda path: None)

    def fail(args, **kwargs):
        if kind == "timeout":
            raise subprocess.TimeoutExpired(args, 1, output=b"incomplete")
        return subprocess.CompletedProcess(args, 3, b"incomplete", b"failed")

    monkeypatch.setattr(subprocess, "run", fail)
    work = tmp_path / "work"
    run = ownsei.translator(None, "cpu", {"ownsei_workdir": work})
    with pytest.raises((subprocess.TimeoutExpired, RuntimeError)) as error:
        run(task())
    assert error.value.attempts[0]["reply"] == "incomplete"
    assert error.value.attempts[0]["reason"]
    assert not list(work.iterdir())
    assert model.exists()


def test_vulkan_flags_are_explicit_without_starting_an_accelerator():
    args = ownsei._command("decoder.exe", "verified.gguf", True, 3, 99)
    assert "--gpu-layers" in args and args[args.index("--gpu-layers") + 1] == "99"
    assert "--offline" in args and "--device" not in args
    assert args[args.index("--ctx-size") + 1] == str(ownsei.CONTEXT_SIZE)
    with pytest.raises(ValueError):
        ownsei._handler(emit(""), same, batch_size=0)
