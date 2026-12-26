"""Audited subprocess jobs with per-item checkpoints and deterministic seeds."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time

from .common import ROOT, digest, load, seed_for, write, sha


def runtime(stage: str) -> Path:
    name = "voxcpm2" if stage=="generate" else "qwen_asr"
    if stage=="qwen_voice":
        name="qwen_tts"
    tail = Path("Scripts/python.exe") if os.name=="nt" else Path("bin/python")
    path = ROOT / ".venv" / tail if stage in {"whisper","omni","evidence"} else ROOT / ".runtimes" / name / tail
    if not path.is_file():
        raise FileNotFoundError(f"Install the {name} runtime first: {path}")
    return path


class Jobs:
    def __init__(self, directory: Path, config: dict, version: str):
        self.directory = directory.resolve()
        self.config = config
        self.version = version
        self.events: list[dict] = []

    def run(self, stage: str, name: str, tasks: list[dict]) -> dict[str,dict]:
        if not tasks:
            return {}
        d=self.directory/"jobs"
        records=d/name
        records.mkdir(exist_ok=True,parents=True)
        current={}
        pending=[]
        for entry in tasks:
            item=dict(entry)
            key=item["key"]
            if key in current or not key or any(x not in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_-" for x in key):
                raise ValueError("Invalid or repeated task key: "+key)
            item.setdefault("seed",seed_for(self.config["seed"],name,key))
            sig=digest([self.version,self.config,stage,name,item])
            item.update(signature=sig,record=str(records/(key+".json")))
            current[key]=item
            path=Path(item["record"])
            if path.exists():
                saved=load(path)
                if saved["signature"]!=sig:
                    raise RuntimeError(f"Existing job configuration mismatch: {name}/{key}")
                if saved["status"]=="ok":
                    if "output" not in item:
                        continue
                    out=Path(item["output"])
                    if out.is_file() and saved["result"].get("file_sha256")==sha(out):
                        continue
            pending.append(item)
        started=time.monotonic()
        cmd=[str(runtime(stage)),"-X","utf8","-B","-u","-m","src.asmr_remake.worker",str(d/(name+".json"))]
        rc=0
        if pending:
            write(d/(name+".json"), {"stage":stage,"device":self.config["device"],
                                     "config":self.config,"tasks":pending})
            print(f"{name} · {len(pending)} jobs",flush=True)
            env=os.environ.copy()
            env.update(PYTHONHASHSEED=str(self.config["seed"]),PYTHONUTF8="1",PYTHONNOUSERSITE="1")
            with (d/(name+".log")).open("a",encoding="utf8") as log:
                handle=subprocess.run(cmd,cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT,
                                      check=False)
                rc=handle.returncode
        seconds=round(time.monotonic()-started,5)
        event=dict(name=name,stage=stage,command=cmd,returncode=rc,tasks=len(current),
                   scheduled=len(pending),seconds=seconds)
        self.events.append(event)
        with (d/"history.jsonl").open("a",encoding="utf8") as f:
            import json
            f.write(json.dumps(event,ensure_ascii=False)+"\n")
        if rc!=0:
            tail=(d/(name+".log")).read_text("utf8",errors="replace")[-1400:]
            print(f"Worker {stage} exited {rc}, keeping completed records. {tail}",flush=True)
        data={}
        for k,item in current.items():
            record=Path(item["record"])
            saved=load(record) if record.is_file() else None
            if saved and saved["signature"]==item["signature"] and saved["status"]=="ok" and "output" in item:
                out=Path(item["output"])
                if not out.is_file() or sha(out)!=saved["result"].get("file_sha256"):
                    saved=None
            if not saved or saved["signature"]!=item["signature"]:
                saved=dict(key=k,seed=item["seed"],signature=item["signature"],status="failed",
                           seconds=0.,result={"exception":"IncompleteWorker",
                           "message":f"exit={rc}, no verifiable result, see jobs/{name}.log"})
                write(record,saved)
            data[k]=saved
        print(name, "finished", round(seconds,1), "s", sum(v["status"]!="ok" for v in data.values()),
              "failed",flush=True)
        return data
