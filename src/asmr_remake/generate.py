"""Whole-utterance source-conditioned synthesis, with no phoneme or manual edits."""
from __future__ import annotations

from pathlib import Path
import math
import re

import numpy as np

from .common import SR, TTS, pcm_sha, save_audio


def delivery(features:dict,intent:str,*,density:float,retry:bool=False)->str:
    whispered=features["whisper_probability"]>=.49 and features["voiced_ratio"]<.46
    soft="贴着耳朵用气声说悄悄话，极轻的耳语" if whispered else "近距离轻柔地小声说话，带着自然的呼吸"
    mood={"guide":"耐心地陪着对方一起做动作","ask":"轻轻地询问",
          "play":"带着一点笑意","soft":"亲切地对一个人说","calm":"放松平静地讲述"}.get(intent,"")
    pace="语速稍快，连贯轻读" if density>1.14 else "放慢语速，轻轻拖长尾音" if density<.74 else "自然而连贯"
    if retry:
        pace="稍快些，轻声连读" if density>.82 else "轻声慢慢说"
    end=""
    if (features.get("pitch_confidence") or 0)>=.57 and features["voiced_ratio"]>.26:
        delta=features.get("f0_slope_st") or 0
        if delta>1.2:
            end="尾音轻轻上扬"
        elif delta<-1.5:
            end="说到最后轻轻落下"
    return "，".join(z for z in (soft,mood,pace,end) if z)


def tts_text(text,target):
    out=text.strip(" \t，,、")
    if not out or re.search(r"[\[\]（）(){}<>]",out):
        raise ValueError("Empty or nonverbal markup in TTS content")
    if out[-1] not in "?!。！？.～…":
        out+="。" if target in {"zh","ja"} else "."
    return out


def _warm_codec(torch, backend):
    """Prime the VAE without consuming a user's reference or a sentence seed.

    With the pinned VoxCPM2 build a fresh encoder and decoder both produce
    different first-call results. Retry, resume and batch order must not make
    a particular real utterance the one used to initialize the codec.
    """
    samples = int(backend.chunk_size * backend.patch_size) * 5
    with torch.inference_mode():
        silence = torch.zeros((1, samples), device=backend.device)
        for _ in range(2):
            latent = backend.audio_vae.encode(silence, backend._encode_sample_rate)
            backend.audio_vae.decode(latent)


def synthesizer(torch,device,config):
    from voxcpm import VoxCPM
    model=VoxCPM.from_pretrained(str(TTS),device=device,optimize=False,
                               local_files_only=True,load_denoiser=False)
    if model.tts_model.sample_rate!=SR:
        raise RuntimeError("Expected 48 kHz synthesis")
    _warm_codec(torch, model.tts_model)
    def call(task):
        spoken=tts_text(task["text"],task["target"])
        continuation=task.get("strategy")=="continuation"
        opts={"reference_wav_path":task["reference"]}
        if continuation:
            prompt=task["prompt_text"].strip()
            if not prompt:
                raise ValueError("Empty reference transcript")
            if prompt[-1] not in "。？！.?!、，,":
                prompt+="。"
            opts.update(prompt_wav_path=task["prompt_audio"],prompt_text=prompt)
        elif task.get("style"):
            spoken=f"({task['style']}){spoken}"
        # Leave generous headroom. An overrun is rejected, never cut into a word.
        max_tokens=int(math.ceil((task["speech_s"]*2.5+2.)/.16))+6
        cfg=float(task.get("cfg",1.95))
        steps=int(config.get("tts_steps",12))
        audio=model.generate(text=spoken,cfg_value=cfg,inference_timesteps=steps,
                             retry_badcase=False,max_len=max_tokens,**opts)
        wave=np.asarray(audio,dtype="f").reshape(-1)
        if len(wave)<.055*SR or not np.isfinite(wave).all() or np.max(np.abs(wave))<1e-6:
            raise ValueError("Unusable synthesis")
        save_audio(Path(task["output"]),wave)
        return dict(model="VoxCPM2",strategy=task["strategy"],steps=steps,cfg=cfg,spoken=spoken,
                    max_tokens=max_tokens,seconds=len(wave)/SR,pcm_sha256=pcm_sha(wave),
                    likely_truncated=len(wave)/SR>=(max_tokens-1)*.16)
    return call
