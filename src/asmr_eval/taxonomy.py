"""Evaluate the original LAION voice taxonomy on fixed 16 kHz development audio."""
from __future__ import annotations

import argparse
import collections
import io
import os
from pathlib import Path
import pickle
import platform
import sys
import time

import numpy as np
import soundfile as sf

from src.asmr_remake.common import ROOT, load, sha, pcm_sha, write

HOME=ROOT/"models/asmr_eval/taxonomy"
PINS=Path(__file__).with_name("taxonomy_pins.json")


def files(home,offline):
    from scripts.setup_asmr_remake_models import get
    for entry in load(PINS):
        path=home/entry["repo"].split("/")[-1]
        for name,size,fingerprint in sorted(entry["files"],key=lambda it:it[1]):
            url="https://huggingface.co/{}/resolve/{}/{}".format(entry["repo"],entry["revision"],name)
            get(url,path/name,size,fingerprint,offline=offline)


def classifiers(path):
    """Read the pinned numpy + Torch weights without permitting arbitrary globals."""
    import torch
    signature="e45907239eca990b60fee15c5cc9b6763cbad097567e0c64c4cb8eea75ef83e7"
    if sha(path)!=signature:
        raise ValueError("Unexpected LAION model checkpoint")
    arrays=np._core.multiarray if hasattr(np,"_core") else np.core.multiarray
    def storage(data):
        return torch.load(io.BytesIO(data),map_location="cpu",weights_only=True)

    permitted={
        ("collections","OrderedDict"):collections.OrderedDict,
        ("numpy","dtype"):np.dtype, ("numpy","ndarray"):np.ndarray,
        ("torch._utils","_rebuild_tensor_v2"):torch._utils._rebuild_tensor_v2,
        ("torch.storage","_load_from_bytes"):storage,
    }
    for mod in ("numpy.core.multiarray","numpy._core.multiarray"):
        permitted[(mod,"scalar")]=arrays.scalar
        permitted[(mod,"_reconstruct")]=arrays._reconstruct
    class Weights(pickle.Unpickler):
        def find_class(self,module,name):
            if (module,name) not in permitted:
                raise pickle.UnpicklingError(f"Unrecognized global {module}.{name}")
            return permitted[module,name]
    with path.open("rb") as src:
        weights=Weights(src).load()
    if len(weights)!=57:
        raise ValueError("Unexpected number of dimensions")
    return {str(k):v for k,v in weights.items()}


def classify(features: np.ndarray, heads:dict):
    import torch
    from torch.nn import functional as F
    results=[{} for _ in range(len(features))]
    for name,head in sorted(heads.items()):
        state=head["model_state"]
        z=(features-head["pca_mean"]) @ head["pca_components"].T
        hidden=F.relu(F.linear(torch.as_tensor(z,dtype=torch.float32),
                               state["net.0.weight"],state["net.0.bias"]))
        logits=F.linear(hidden,state["net.2.weight"],state["net.2.bias"])
        p=torch.softmax(logits,dim=-1).numpy()
        mapping={int(k):int(v) for k,v in head["label_to_val"].items()}
        levels=np.array([mapping[i] for i in range(p.shape[1])],dtype=np.float64)
        for row,dist in zip(results,p,strict=True):
            j=int(np.argmax(dist))
            row[name]=dict(value=int(levels[j]),confidence=float(dist[j]),
                           mean=float(dist@levels),probs={str(mapping[i]):float(q) for i,q in enumerate(dist)})
    return results


def pool(high, low, sizes):
    # LAION uses an unmasked 30 s input, then time-restricted temporal mean pooling.
    def halves(x,n):
        n=max(min(int(n/16000*50),1500),2)
        return x[:n//2].mean(0), x[n//2:n].mean(0)
    import torch
    return torch.stack([torch.cat((*halves(x,n), *halves(y,n))) for x,y,n in
                        zip(high,low,sizes,strict=True)]).float().cpu().numpy()


def build(home,device):
    import torch
    from transformers import WhisperModel, WhisperFeatureExtractor
    # Force local, trusted architecture + safe tensor weights on both encoders.
    opts=dict(local_files_only=True, use_safetensors=True, dtype=torch.float32)
    extract=WhisperFeatureExtractor.from_pretrained(home/"BUD-E-Whisper",local_files_only=True)
    encoders=[WhisperModel.from_pretrained(home/name,**opts).encoder.to(device).eval()
              for name in ("BUD-E-Whisper_V1.1","BUD-E-Whisper")]
    heads=classifiers(home/"Voice-Taxonomy-57"/"taxonomy_classifiers.pkl")
    def features(wavs):
        data=[np.pad(x.astype(np.float64),(0,max(0,480000-len(x)))) for x in wavs]
        mel=extract(data,sampling_rate=16000,return_tensors="pt").input_features.to(device)
        high,low=[encoder(mel).last_hidden_state for encoder in encoders]
        return pool(high,low,[len(y) for y in wavs])
    return extract, encoders, heads, features


def validate_inputs(items):
    seen=set()
    for item in items:
        if item["id"] in seen:
            raise ValueError("Duplicate input id")
        seen.add(item["id"])
    if not seen:
        raise ValueError("Empty evaluation corpus")


def load_input(it):
    p=Path(it["path"])
    if "sha256" in it and sha(p)!=it["sha256"]:
        raise ValueError("File hash mismatch")
    x,sr=sf.read(p,dtype="float32")
    if sr!=16000 or x.ndim!=1 or len(x)<1600 or not np.isfinite(x).all():
        raise ValueError("Expected finite mono 16 kHz audio >= 0.1 s")
    fingerprint=pcm_sha(x)
    if "pcm_sha256" in it and fingerprint!=it["pcm_sha256"]:
        raise ValueError("PCM hash mismatch")
    return x


def score_batch(items,evaluate):
    rows=[dict(id=it["id"]) for it in items]
    valid=[]
    for row,item in zip(rows,items,strict=True):
        try:
            x=load_input(item)
            row.update(pcm_sha256=pcm_sha(x),duration=len(x)/16000)
            valid.append((row,x))
        except Exception as e:
            row["error"]=str(e)
    def run(inputs):
        if not inputs:
            return
        try:
            outputs=evaluate([x for _,x in inputs])
            for (row,_), result in zip(inputs,outputs,strict=True):
                row.update(scores={k:v["mean"] for k,v in result.items()},prediction=result)
        except Exception as e:
            if len(inputs)==1:
                inputs[0][0]["error"]=str(e)
                return
            j=len(inputs)//2
            run(inputs[:j])
            run(inputs[j:])
    run(valid)
    return rows


def run_once(manifest,home,device,batch):
    import torch
    torch.manual_seed(197)
    start=time.monotonic()
    _,_,heads,features=build(home,device)
    t=time.monotonic()
    results=[]
    with torch.inference_mode():
        for i in range(0,len(manifest),batch):
            results+=score_batch(manifest[i:i+batch],lambda audio:classify(features(audio),heads))
            if i%(batch*5)==0:
                print(len(results),"/",len(manifest),round(time.monotonic()-t,1),"s",flush=True)
    return dict(model_load_s=t-start,inference_s=time.monotonic()-t),results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest",type=Path)
    parser.add_argument("--output",type=Path)
    parser.add_argument("--home",type=Path,default=HOME)
    parser.add_argument("--device",choices=["cpu","cuda"],default="cuda")
    parser.add_argument("--batch",type=int,default=5)
    parser.add_argument("--repeats",type=int,default=2)
    parser.add_argument("--download",action="store_true")
    args=parser.parse_args()
    files(args.home,not args.download)
    if args.download and not args.manifest:
        return
    if not args.manifest or not args.output or min(args.batch,args.repeats)<1:
        parser.error("Require manifest, output, positive batch and repeats")
    inputs=load(args.manifest)["items"]
    validate_inputs(inputs)
    os.environ.update(HF_HUB_OFFLINE="1",TOKENIZERS_PARALLELISM="false",OMP_NUM_THREADS="2",
                      CUBLAS_WORKSPACE_CONFIG=":4096:8",TRANSFORMERS_OFFLINE="1")
    import torch
    import transformers
    torch.set_num_threads(2)
    if args.device=="cuda":
        torch.cuda.set_per_process_memory_fraction(.36)
        torch.backends.cuda.matmul.allow_tf32=False
        torch.backends.cudnn.benchmark=False
        torch.backends.cudnn.allow_tf32=False
    record=dict(manifest_sha256=sha(args.manifest),pins=load(PINS),command=sys.argv,
                device=args.device,gpu=torch.cuda.get_device_name() if args.device=="cuda" else None,
                batch=args.batch,repeats=args.repeats,timing=[],environment={
                    "python":platform.python_version(),"numpy":np.__version__,"torch":torch.__version__,
                    "transformers":transformers.__version__,"soundfile":sf.__version__})
    import gc
    for repeat in range(args.repeats):
        times,rows=run_once(inputs,args.home,args.device,args.batch)
        record["timing"].append(times)
        if repeat==0:
            record["items"]=rows
        else:
            diffs=[]
            changed=0
            for a,b in zip(record["items"],rows,strict=True):
                if a["id"]!=b["id"]:
                    raise ValueError("Changed input sequence")
                if a.get("error") or b.get("error"):
                    a.setdefault("recheck_error",[]).append(b.get("error","prior run failed"))
                    continue
                d=max(abs(a["scores"][k]-b["scores"][k]) for k in b["scores"])
                flips=sum(a["prediction"][k]["value"]!=v["value"] for k,v in b["prediction"].items())
                changed+=flips
                diffs.append(d)
                a.setdefault("recheck",[]).append(dict(max_abs_delta=d,flips=flips))
            record.setdefault("stability",[]).append(dict(paired=len(diffs),max_abs_delta=max(diffs,default=None),
                                                        flips=changed))
        print(times,record.get("stability"),flush=True)
        gc.collect()
        if args.device=="cuda":
            torch.cuda.empty_cache()
    record["failures"]=sum("error" in it for it in record["items"])
    write(args.output,record)


if __name__=="__main__":
    main()
