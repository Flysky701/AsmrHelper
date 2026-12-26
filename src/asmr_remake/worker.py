"""Local model workers. Each model lives in its own offline runtime."""
from __future__ import annotations

import os
from pathlib import Path
import random
import sys
import time
import traceback

import numpy as np

from .analysis_audio import asr_audio, asr_views, prepare_guide, link
from .common import ALIGN, ASR, EXTRA, LANGUAGES, SR, load, pcm_sha, save_audio, sound, write, sha


def configure(cache: Path, device: str):
    for key in ("TMP", "TEMP", "TORCHINDUCTOR_CACHE_DIR", "TRITON_CACHE_DIR",
                "NUMBA_CACHE_DIR", "HF_MODULES_CACHE", "MPLCONFIGDIR"):
        d = cache / key
        d.mkdir(exist_ok=True,parents=True)
        os.environ[key] = str(d)
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                      TOKENIZERS_PARALLELISM="false", OMP_NUM_THREADS="4",
                      CUBLAS_WORKSPACE_CONFIG=":4096:8", TQDM_DISABLE="1")
    if device == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
    import torch
    torch.set_num_threads(4)
    if device == "cuda":
        if not torch.cuda.is_available():
            raise RuntimeError("No CUDA device available in the selected runtime")
        info = torch.cuda.get_device_properties(0)
        free = torch.cuda.mem_get_info()[0]
        print("gpu", info.name, round(free / 2**30, 2), "GiB free",flush=True)
        if free < 3.5 * 2**30:
            raise RuntimeError("Not enough available GPU memory for model initialization")
        torch.cuda.set_per_process_memory_fraction(min(.88,(free-1024**3)/info.total_memory))
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.benchmark = False
    return torch


def seed_model(torch, seed: int):
    np.random.seed(seed)
    random.seed(seed)
    torch.manual_seed(seed)


def isolation(torch, device: str):
    sys.path.insert(0,str(EXTRA / "lib"))
    from inworld.voice_isolation import VoiceIsolator, scan
    scan.BLOCK = 6
    net = VoiceIsolator.load(str(EXTRA/"denoiser.safetensors"), device=device, mode="offline",
                             precision="fp32")

    def call(task):
        src = sound(Path(task["source"]))
        x, hp, ratio = prepare_guide(src)
        ears=[]
        for ch in range(2):
            if ch and np.array_equal(x[:,0],x[:,1]):
                ears.append(ears[0])
            else:
                data = np.ascontiguousarray(x[:,ch], dtype=np.float32)
                y = net.isolate(data, SR)
                if torch.is_tensor(y):
                    y = y.detach().cpu().numpy()
                ears.append(np.asarray(y,dtype="f").reshape(-1))
        z = np.column_stack(ears)
        if z.shape != x.shape:
            raise ValueError(f"Rendered guide shape {z.shape}, expected {x.shape}")
        save_audio(Path(task["output"]),z)
        return {"frames":len(z),"highpass_hz":hp,"pressure_delta_db":ratio,
                "guide_pcm":pcm_sha(z)}
    return call


def recognition(torch, device: str, *, align: bool):
    from qwen_asr import Qwen3ASRModel
    precision = torch.bfloat16 if device=="cuda" else torch.float32
    loc="cuda:0" if device=="cuda" else "cpu"
    kw={"device_map":loc,"dtype":precision,"local_files_only":True}
    options={"forced_aligner":str(ALIGN),"forced_aligner_kwargs":kw.copy()} if align else {}
    model=Qwen3ASRModel.from_pretrained(str(ASR),attn_implementation="sdpa",
          max_inference_batch_size=4,max_new_tokens=240,**options,**kw)

    def call(task):
        lang=LANGUAGES.get(task["language"])
        if align:
            x=sound(Path(task["source"]))
            v=sound(Path(task["guide"]))
            entries=asr_views(x,v)
        elif "regions" in task:
            entries={}
            near=link(sound(Path(task["guide"])))
            for r in task["regions"]:
                start,stop=round(r["start"]*SR),round(r["end"]*SR)
                y=near[start:stop]
                # A little external silence helps recognition of a very short vocalization.
                entries[r["key"]]=np.pad(y,(SR//8,SR//8))
        else:
            entries={item["key"]:sound(Path(item["path"]),mono=True)
                     for item in task["files"]}
        keys=list(entries)
        signals=[(asr_audio(entries[k],align and k!="voice"),16000) for k in keys]
        params=dict(language=lang,return_time_stamps=align)
        result={}
        # A failed alignment in one view must not remove all other observations.
        try:
            values=model.transcribe(audio=signals,**params)
        except (ValueError, IndexError, RuntimeError) as group_error:
            print("retry individually",type(group_error).__name__,flush=True)
            values=[]
            for key, data in zip(keys, signals,strict=True):
                try:
                    values.extend(model.transcribe(audio=data,**params))
                except (ValueError, IndexError, RuntimeError) as error:
                    result[key]={"text":"","words":[],"error":str(error)[:240]}
                    values.append(None)
        for k,value in zip(keys,values,strict=True):
            if value is None:
                continue
            stamps=getattr(value,"time_stamps",None)
            words=[dict(text=it.text,start=float(it.start_time),end=float(it.end_time))
                   for it in stamps] if stamps else []
            result[k]=dict(text=value.text, language=value.language, words=words)
        return {"views":result}
    return call


def dispatch(stage: str, torch, device: str, config: dict):
    if stage=="evidence":
        from .acoustic_evidence import ranker
        return ranker(torch,device,config)
    if stage=="onsets":
        from .onsets import evaluator
        return evaluator(torch,device,config)
    if stage=="whisper":
        from .whisper import recognizer
        return recognizer(torch,device,config)
    if stage=="isolate":
        return isolation(torch,device)
    if stage in {"recognize","verify","localize"}:
        return recognition(torch,device,align=stage=="recognize")
    if stage=="q35":
        from .dialogue import translator
        return translator(torch,device,config)
    if stage=="ownsei":
        from .ownsei import translator
        return translator(torch,device,config)
    if stage=="hymt":
        from .hymt import translator
        return translator(torch,device,config)
    if stage=="translate":
        from .translate import translator
        return translator(torch,device,config)
    if stage=="qwen_voice":
        from .qwen_voice import synthesizer
        return synthesizer(torch,device,config)
    if stage=="omni":
        from .omni import synthesizer
        return synthesizer(torch,device,config)
    if stage=="generate":
        from .generate import synthesizer
        return synthesizer(torch,device,config)
    raise ValueError(f"Unknown model stage {stage!r}")


def main(path: Path) -> None:
    batch=load(path)
    t0=time.monotonic()
    torch=configure(path.parent.parent/"cache",batch["device"])
    seed_model(torch,batch["config"]["seed"])
    handler=dispatch(batch["stage"], torch, batch["device"], batch["config"])
    print("loaded",batch["stage"],round(time.monotonic()-t0,2),flush=True)
    with torch.inference_mode():
        for task in batch["tasks"]:
            tic=time.monotonic()
            try:
                seed_model(torch,task["seed"])
                payload=handler(task)
                if task.get("output"):
                    payload["file_sha256"]=sha(Path(task["output"]))
                status="ok"
            except Exception as exc:
                traceback.print_exc()
                payload={"exception":type(exc).__name__,"message":str(exc)[:1000]}
                status="failed"
                if batch["device"]=="cuda":
                    torch.cuda.empty_cache()
            elapsed=round(time.monotonic()-tic,5)
            record={"key":task["key"],"seed":task["seed"],"signature":task["signature"],
                    "status":status,"seconds":elapsed,"result":payload}
            write(Path(task["record"]),record)
            print(task["key"], status, elapsed,flush=True)


if __name__=="__main__":
    main(Path(sys.argv[1]))
