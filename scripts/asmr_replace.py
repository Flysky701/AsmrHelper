"""Reproducible offline ASMR dialogue replacement. Run from the project environment."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from src.asmr_remake.common import LANGUAGES, load, sha  # noqa: E402
from src.asmr_remake.freeze import seal, verify  # noqa: E402
from src.asmr_remake.workflow import run, settings  # noqa: E402
from src.asmr_remake.comparison import compare_runs  # noqa: E402


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    subs=p.add_subparsers(dest="command",required=True)
    q=subs.add_parser("lock",help="Freeze model digests, runtime versions, parameters and source files")
    q.add_argument("--out",type=Path,required=True)
    q.add_argument("--target",choices=list(LANGUAGES),default="zh")
    q.add_argument("--seed",type=int,default=197)
    q.add_argument("--device",choices=["cuda","cpu"],default="cuda")
    q.add_argument("--steps",type=int,default=12)
    q.add_argument("--variants",type=int,default=2)
    q.add_argument("--retries",type=int,default=1)
    q.add_argument("--qwen-voice",action="store_true",help="Use Qwen3-TTS ICL as a second voice backend")
    q.add_argument("--routes",help="Comma-separated strategies for generation and retries. "
                   "Choices: direct,compact,natural,plain,continuation,qwen_icl,omni_icl,omni_room, "
                   "omni_zh,omni_join,omni_dual (last three for Mandarin retries). "
                   "OmniVoice is an opt-in, non-commercial research model.")
    q.add_argument("--hymt",action="store_true",help="Use the optional Hy-MT2 translation model")
    q.add_argument("--ownsei",action="store_true",help="Use local Ownsei for Japanese to Chinese")
    q.add_argument("--cadence",action="store_true",help="Score speech landmarks and align whole takes")
    q.add_argument("--ambience",action="store_true",help="Restore side ambience for stable central voices")
    q.add_argument("--q35",action="store_true",help="Translate English to Mandarin using ASR alternatives and local Qwen3.5")
    q.add_argument("--reconcile",action="store_true",help="Check Japanese agreement and compare English ASR alternatives with audio when using --q35")
    q.add_argument("--rain",action="store_true",help="Protect stable background textures using nearby context")
    q.add_argument("--onsets",action="store_true",help="Audit new leading breaths with two forced alignments, requires --cadence")
    q.add_argument("--continuity",action="store_true",help="Select whole takes jointly across compatible nearby lines")
    q.add_argument("--refinement",action="store_true",help="Run all retry routes in a second batch for every eligible cue")
    q.add_argument("--stems",action="store_true",help="Retain separate 48 kHz background and replacement voice")
    v=subs.add_parser("verify",help="Re-hash and validate a model lock")
    v.add_argument("--lock",type=Path,required=True)
    x=subs.add_parser("run",help="Process every input in the manifest, with deterministic retries")
    x.add_argument("--manifest",type=Path,required=True)
    x.add_argument("--lock",type=Path,required=True)
    x.add_argument("--out",type=Path,required=True)
    x.add_argument("--resume",action="store_true",help="Reuse only matching per-task checkpoints")
    c=subs.add_parser("compare",help="Compare independently rendered output and decision records")
    c.add_argument("--a",type=Path,required=True)
    c.add_argument("--b",type=Path,required=True)
    c.add_argument("--out",type=Path,required=True)
    args=p.parse_args(argv)
    if args.command=="compare":
        report=compare_runs(args.a,args.b,args.out)
        print(json.dumps(report["summary"],ensure_ascii=False,indent=2))
        return 0
    if args.command=="lock":
        config=settings(target=args.target,device=args.device,seed=args.seed,steps=args.steps,
                        variants=args.variants,retries=args.retries,qwen_voice=args.qwen_voice,
                        hymt=args.hymt,stems=args.stems,ownsei=args.ownsei,
                        cadence=args.cadence,ambience=args.ambience,rain=args.rain,
                        q35=args.q35,reconcile=args.reconcile,refinement=args.refinement,onsets=args.onsets,
                        continuity=args.continuity,
                        routes=args.routes.split(",") if args.routes else None)
        state=seal(args.out,config)
    else:
        state=verify(args.lock)
    print("Pipeline",state["fingerprint"],len(state["files"]),"files",flush=True)
    if args.command=="run":
        manifest=load(args.manifest)
        locked=manifest.get("pipeline_lock")
        if locked and locked.get("sha256")!=sha(args.lock):
            p.error("This holdout is sealed against a different pipeline lock")
        if locked:
            from scripts.asmr_holdout import verify as verify_set
            verify_set(args.manifest)
        report=run(args.manifest,args.out,state,resume=args.resume)
        return int(bool(report["items"]) and all(r["status"]=="failed" for r in report["items"]))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
