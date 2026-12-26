"""Offline, turn-aligned dialog translation with Tencent Hy-MT2-1.8B.

Uses the installed Transformers implementation and the official tokenizer, with
no external code or network lookups. Each batch is a continuous passage. If the
model drops an index, retry in smaller groups with surrounding lines as context.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from .common import EXTRA, clean_text
from .translate import _spoken, budget, units, valid_text

MODEL = "Hy-MT2-1.8B"
REVISION = "2518b5470cae9c6752518a7b2d2cdbebcde2e622"
_LANG = {
    "zh": "简体中文",
    "en": "英语",
    "ja": "日语",
    "ko": "韩语",
    "it": "意大利语",
    "es": "西班牙语",
    "de": "德语",
    "fr": "法语",
    "ru": "俄语",
}
_INDEXED = re.compile(r"^\s*(?:\[(\d+)\]|(\d+)[.、:：])\s*(.+?)\s*$")


def _input_text(entry: dict) -> str:
    # Dialogue supplied by an ASR worker must not introduce template tokens.
    return clean_text(entry["text"]).replace("<｜hy_", "＜｜hy_")


def _prompt(entries, source, target, before, after, *, compact=False):
    context = []
    if before:
        context.append("前文：" + " ".join(map(_input_text, before)))
    if after:
        context.append("后文：" + " ".join(map(_input_text, after)))
    prefix = "〖背景信息，仅供理解，不翻译〗\n" + "\n".join(context) + "\n" if context else ""
    style = "尽量简短的口语" if compact else "自然、轻柔的日常口语"
    instruction = (
        f"请结合上下文，把下面的{_LANG[source]}对话翻译成{_LANG[target]}。"
        f"用{style}，保留说话人的动作、语气、重复和称呼。原文是语音转写，"
        "遇到明显的同音错字，请根据语境理解。只输出译文，不要解释。"
    )
    if len(entries) == 1:
        body = _input_text(entries[0])
    else:
        instruction += (
            "前后行可能是同一句话的不同部分。保持每行开头的编号和换行，"
            "逐行对应，不要合并或重复上下行的内容。"
        )
        body = "\n".join(f"[{i}] {_input_text(entry)}" for i, entry in enumerate(entries, 1))
    return f"{prefix}{instruction}\n\n{body}"


def _decode(raw, count, target):
    stripped = raw.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        stripped = "\n".join(stripped.splitlines()[1:-1])
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) != count:
        raise ValueError(f"Expected {count} translations, got {len(lines)}")
    output = []
    for i, line in enumerate(lines, 1):
        if count > 1:
            numbered = _INDEXED.fullmatch(line)
            if not numbered or int(numbered[1] or numbered[2]) != i:
                raise ValueError(f"Missing or reordered line {i}")
            line = numbered[3]
        line = _spoken(line)
        if not valid_text(line, target):
            raise ValueError(f"Invalid target-language line {i}")
        output.append(line)
    return output


def _line(entry, text, short, target):
    limit = budget(entry["speech_s"], target)
    # A second pass only supplies alternatives for lines over their time budget.
    # Retain the original choice elsewhere, even if another line needed a retry.
    if not short or units(text, target) <= limit or units(short, target) >= units(text, target):
        short = text
    # Hy-MT translates, without an independent prosody classifier. The generic
    # soft delivery is a synthesis hint, not a measured emotion.
    intent = "ask" if re.search(r"[?？]", text) else "soft"
    if not text:
        intent = "unclear" if any(ch.isalnum() for ch in entry["text"]) else "sound"
    row = dict(
        key=entry["key"],
        text=text,
        short=short,
        intent=intent,
        units=units(text, target),
        short_units=units(short, target),
        budget=limit,
    )
    if intent == "unclear":
        row["error"] = "translation_parse_error"
    return row


def _handler(generate: Callable[[str, int], str], *, compact=False):
    def call(task):
        source, target = task["source_lang"], task["target"]
        if source not in _LANG or target not in _LANG:
            raise ValueError(f"Unsupported language pair {source} to {target}")
        entries = task["entries"]
        attempts = []

        def translate(start, end, *, brief=False):
            selected = entries[start:end]
            before = entries[max(0, start - 2) : start]
            after = entries[end : end + 2]
            prompt = _prompt(selected, source, target, before, after, compact=brief)
            raw = generate(prompt, len(selected))
            log = {
                "ids": [r["key"] for r in selected],
                "attempt": len(attempts) + 1,
                "mode": "compact" if brief else "dialogue",
                "reply": raw,
            }
            attempts.append(log)
            try:
                return _decode(raw, len(selected), target)
            except ValueError as error:
                log["reason"] = str(error)
            if len(selected) > 1:
                mid = (start + end) // 2
                return translate(start, mid, brief=brief) + translate(mid, end, brief=brief)
            if not brief and (before or after):
                raw = generate(_prompt(selected, source, target, [], []), 1)
                log = {
                    "ids": [selected[0]["key"]],
                    "attempt": len(attempts) + 1,
                    "mode": "solo",
                    "reply": raw,
                }
                attempts.append(log)
                try:
                    return _decode(raw, 1, target)
                except ValueError as error:
                    log["reason"] = str(error)
            return [""]

        lines = []
        for start in range(0, len(entries), 10):
            end = min(len(entries), start + 10)
            selected = entries[start:end]
            full = translate(start, end)
            over = any(
                units(t, target) > budget(row["speech_s"], target)
                for row, t in zip(selected, full, strict=True)
            )
            short = translate(start, end, brief=True) if compact and over else full
            for row, text, alternative in zip(selected, full, short, strict=True):
                if not any(ch.isalnum() for ch in row["text"]):
                    text = alternative = ""
                lines.append(_line(row, text, alternative, target))
        return {"lines": lines, "attempts": attempts}

    return call


def translator(torch, device, config):
    """Create a local worker compatible with the contextual translation task schema."""
    from transformers import AutoModelForCausalLM, AutoTokenizer

    path = EXTRA / MODEL
    if not (path / "model.safetensors").is_file():
        raise FileNotFoundError(f"Missing local tencent/{MODEL} weights in {path}")
    # The tokenizer has its own digit/CJK pre-tokenization rules. Do not let
    # older Transformers apply a Mistral-only regex to this Hunyuan snapshot.
    tok = AutoTokenizer.from_pretrained(
        path, local_files_only=True, trust_remote_code=False, fix_mistral_regex=False
    )
    net = AutoModelForCausalLM.from_pretrained(
        path,
        dtype=torch.bfloat16,
        device_map=device,
        local_files_only=True,
        trust_remote_code=False,
        use_safetensors=True,
        attn_implementation="sdpa",
    ).eval()

    def generate(prompt, count):
        rendered = tok.apply_chat_template(
            [{"role": "user", "content": prompt}], tokenize=False, add_generation_prompt=True
        )
        data = tok(
            rendered, return_tensors="pt", add_special_tokens=False, return_token_type_ids=False
        ).to(device)
        with torch.inference_mode():
            output = net.generate(
                input_ids=data.input_ids,
                attention_mask=data.attention_mask,
                do_sample=False,
                temperature=1.0,
                top_p=1.0,
                top_k=50,
                repetition_penalty=1.05,
                max_new_tokens=min(4096, 96 + count * 72),
                pad_token_id=tok.pad_token_id,
            )
        return tok.decode(output[0, data.input_ids.shape[-1] :], skip_special_tokens=True)

    return _handler(generate, compact=bool(config.get("hymt_compact", False)))
