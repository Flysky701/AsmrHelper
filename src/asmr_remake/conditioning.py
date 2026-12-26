"""Two independently encoded prompts, one Chinese waveform decoded by a frozen OmniVoice."""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from .common import sound, SR, sha
from .generate import tts_text
from .analysis_audio import link


def fuse(torch, original, extra, count, weights):
    """Share every proposed target token across both branches before unmasking."""
    second = extra["input_ids"]
    n2 = second.shape[-1]
    parts = weights.to(device=second.device, dtype=torch.float32).view(-1, 1, 1)
    if not count > 0 or not n2 > count:
        raise ValueError("bad target frame count")

    def forward(*, input_ids, audio_mask, attention_mask):
        b, c, n1 = input_ids.shape
        if b != 2 or c != parts.shape[0] or n1 <= count:
            raise ValueError("single request expected")
        if second.shape[:2] != (1, c):
            raise ValueError("invalid second prompt")
        n = max(n1, n2)
        ids = torch.empty((3, c, n), device=input_ids.device, dtype=input_ids.dtype)
        ids.fill_(1024)
        ids[:2, :, :n1].copy_(input_ids)
        ids[2, :, : n2 - count].copy_(second[0, :, :-count])
        ids[2, :, n2 - count : n2].copy_(input_ids[0, :, -count:])
        am = torch.zeros((3, n), device=ids.device, dtype=audio_mask.dtype)
        am[:2, :n1].copy_(audio_mask)
        am[2, :n2].copy_(extra["audio_mask"][0])
        attn = torch.eye(n, dtype=torch.bool, device=ids.device).expand(3, 1, n, n).clone()
        attn[:2, :, :n1, :n1].copy_(attention_mask)
        attn[2, :, :n2, :n2] = True
        y = original(input_ids=ids, audio_mask=am, attention_mask=attn).logits
        result = y[:2, :, :n1].float().clone()
        main = result[0, :, -count:]
        anchor = y[2, :, n2 - count : n2].float()
        main.copy_(torch.lerp(main, anchor, parts))
        return SimpleNamespace(logits=result)

    return forward


@contextmanager
def paired(torch, model, task):
    if model.config.num_audio_codebook != 8 or model.config.audio_mask_id != 1024:
        raise RuntimeError("unexpected codec")
    refs = task["second"]
    if len(task["mix"]) != 8 or any(not 0 <= v <= 1 for v in task["mix"]):
        raise ValueError("Expected eight interpolation weights")
    path = Path(refs["prompt_audio"])
    if sha(path) != refs["sha"]:
        raise ValueError("prompt changed")
    wave = link(sound(path))
    text = tts_text(task["text"], task["target"])
    with torch.inference_mode():
        prompt = model.create_voice_clone_prompt(
            (torch.from_numpy(wave), SR), refs["prompt_text"], preprocess_prompt=False
        )
        count = max(1, int(task["speech_s"] * 25))
        alt = model._prepare_inference_inputs(
            text, count, prompt.ref_text, prompt.ref_audio_tokens, task["target"], None, True
        )
    original = model.forward
    fn = fuse(torch, original, alt, count, torch.tensor(task["mix"]))
    assigned = model.__dict__.get("forward")
    try:
        model.forward = fn
        yield
    finally:
        if assigned is not None:
            model.forward = assigned
        else:
            del model.forward
