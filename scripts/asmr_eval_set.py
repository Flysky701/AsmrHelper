"""Create the fixed, local-only studio4 assessment corpus and masked listening sheets."""
from __future__ import annotations

import argparse
from pathlib import Path
import random
import sys

import numpy as np
import soundfile as sf
from scipy import signal

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.asmr_remake.common import digest, pcm_sha, sha, write  # noqa: E402

SR = 48000
MODEL_SR = 16000
# Label-independent edit windows in source time, derived from the original listening set.
CUTS = {
    1:[(0,1.01),(1.91,3.10),(3.88,7.36),(7.36,10.10),(14.65,17.11),(17.91,19.63),(20.27,22.35),(23.4,24)],
    2:[(2.12,4.25),(5.3,7.1),(9.46,10.99),(13.18,13.68)],
    3:[(1.825,3.965),(4.538,5.773),(7.95,11.232),(12.164,14.323)],
    4:[(1.252,5.115),(7.156,9.626),(10.012,12.966)],
    5:[(6.154,9.86)],
    6:[(.545,1.555),(2.763,3.089),(4.094,5.071),(6.263,7.59),(10.021,11.183),(12.84,14.445)],
}
# These controls have no artificial time change. They are not assumed to be free of
# native recording artefacts. They do not contribute negative speech labels.
CONTROLS = {
    1:[(10.1,14.65,"rub"),(17.11,17.91,"breath_rub")],
    2:[(0,2.12,"breath"),(4.25,5.3,"object"),(7.1,9.46,"breath_object"),(10.99,13.18,"exhale")],
    3:[(5.773,7.95,"rub"),(14.323,18.5,"laugh")],
    4:[(5.115,7.156,"mouth_breath"),(12.966,14.59,"movement")],
    5:[(0,5.1,"tap")],
    6:[(7.59,10.021,"breath_gap"),(11.183,12.84,"breath_gap")],
}
# Archived dry tracks where available. A voice stem may already contain ear transfer/EQ.
STEMS = {
    (1,1):("dry","mix/p11-v-dry"),(1,2):("dry","mix/p11-s-dry"),(1,3):("dry","mix/p11-t-dry"),
    (2,1):("dry","mix/bottle-v6-dry"),(2,2):("dry","mix/bottle-v5-dry"),(2,3):("stem","renderB/bottle5_voice"),
    (3,1):("dry","texture/brush2/legato-dry"),(3,2):("dry","renderB/brush/dry2"),(3,3):("dry","renderB/brush/dry1"),
    (4,1):("stem","texture/speaker-b/v3_voice-it"),(4,2):("dry","texture/polyglot/alpha_it-en_dry"),
    (5,1):("stem","texture/speaker-b/v3_voice-en"),(5,2):("stem","texture/reverse/a_voice"),
    (5,3):("dry","texture/polyglot/alpha_en-it_dry"),(5,4):("stem","texture/paired/en-it-voice"),
    (6,1):("stem","voiceA/guide3/clear_zh"),(6,2):("stem","voiceA/guide3/single_zh"),
    (6,3):("stem","voiceA/guide2/mandarin_zh"),
}
STAGES = [
    ("jp","1-jp",[(.11,1.087),(1.337,2.664)]),
    ("cut","2-cut",[(.11,.848),(1.098,1.987)]),
    ("duration","3-duration",[(.11,1.087),(1.337,2.664)]),
    ("duration_pitch","4-duration-pitch",[(.11,1.087),(1.337,2.664)]),
    ("mixed","5-mixed",[(.11,1.087),(1.337,2.664)]),
]
ADDED = ["01-inflection","02-natural-speed","04-connected","05-held","06-whole"]
RAW = [(3,"L1",2.25,3.03),(3,"L4",10.74,11.66),(4,"R2",4.61,6.265),(4,"R4",14.03,15.0)]


def read(source):
    x,sr = sf.read(source,always_2d=True,dtype="float32")
    if sr != SR or not np.isfinite(x).all() or x.shape[1] not in (1,2):
        raise ValueError("Expected the original mono/stereo 48 kHz assets")
    return x


def channel(x):
    if x.shape[1] == 1:
        return "mono"
    power = np.mean(x.astype("f8")**2,axis=0)
    ild = 10*np.log10((power[0]+1e-14)/(power[1]+1e-14))
    if abs(ild) < 3 and np.mean(x.mean(1)**2) > .15*max(power):
        return "M"
    return "L" if ild>=0 else "R"


def convert(x, ear):
    y = x[:,0] if x.shape[1]==1 or ear=="L" else x[:,1] if ear=="R" else x.mean(axis=1)
    # No duration warping, concatenation, padding, silence stripping or level compression.
    y = signal.resample_poly(y.astype("f8"),1,3)
    rms = float(np.sqrt(np.mean(y*y)))
    gain = min(.80/max(abs(y).max(),1e-12), .05/max(rms,1e-12))
    return np.asarray(y*gain,dtype="<f4"),round(float(gain),8),round(rms,9)


def write_wav(path, y):
    path.parent.mkdir(exist_ok=True,parents=True)
    # No libsndfile PEAK timestamp in these files.
    import struct
    data = np.ascontiguousarray(y,dtype="<f4").tobytes()
    header = struct.pack("<4sI4s4sIHHIIHH4sI",b"RIFF",36+len(data),b"WAVE",b"fmt ",16,
                         3,1,MODEL_SR,4*MODEL_SR,4,32,b"data",len(data))
    path.write_bytes(header+data)


def build(base: Path, archive: Path, dest: Path, seed: int):
    if (dest/"listening.lock.json").exists():
        raise ValueError("This listening set is sealed. Make an independent output directory.")
    rows = []
    sources = {}
    missing = []
    originals = {}
    by_window = {}
    ears = {}

    def add(k,source,a,b,kind,group,track,win,ref=None,ear=None,note="",samples=None):
        name = str(source)
        if name not in sources:
            sources[name] = sha(source)
        x = read(source) if samples is None else samples
        start,end=round(a*SR),round(b*SR)
        if start<0 or end>len(x) or end<=start:
            raise ValueError(f"Cut out of range {k}: {len(x)}, {start}, {end}")
        part = x[start:end]
        use = "mono" if x.shape[1]==1 else (ear or channel(part))
        y,gain,rms = convert(part,use)
        path = dest/"clips"/(k+".wav")
        write_wav(path,y)
        row = dict(id=k,path=str(path.absolute()),ref_id=ref or k,kind=kind,group=group,
                   track=track,window=win,source=name,source_sha256=sources[name],
                   start=a,end=b,seconds=len(y)/MODEL_SR,ear=use,rms=rms,gain=gain,
                   sha256=sha(path),pcm_sha256=pcm_sha(y),note=note)
        rows.append(row)
        return row

    for group,windows in CUTS.items():
        directory, = (base/"studio4").glob(f"{group:02d}-*")
        files = sorted(directory.glob("*.wav"))
        assert len(files)==[0,5,4,4,4,5,4][group]
        for t,src in enumerate(files):
            x = read(src)
            assert src.name.startswith(f"{t:02d}-")
            prefix=f"G{group:02d}-T{t:02d}"
            fref=f"G{group:02d}-T00-FULL"
            add(prefix+"-FULL",src,0,len(x)/SR,"full",group,t,0,ref=fref,ear="M",samples=x)
            for win,(a,b) in enumerate(windows,1):
                key=f"{prefix}-W{win:02d}"
                index=group,win
                ref=f"G{group:02d}-T00-W{win:02d}"
                row=add(key,src,a,b,"mix",group,t,win,ref,ears.get(index),samples=x)
                if not t:
                    originals[index]=ref
                    ears[index]=row["ear"]
                by_window.setdefault(index,[]).append(row)
            if t==0:
                for j,(a,b,label) in enumerate(CONTROLS[group],1):
                    add(f"G{group:02d}-C{j:02d}",src,a,b,"control",group,t,j,note=label,samples=x)
                continue
            spec=STEMS.get((group,t))
            if not spec or not (archive/(spec[1]+".wav")).is_file():
                missing.append(prefix)
                continue
            kind,stem=spec
            p=archive/(stem+".wav")
            y=read(p)
            assert len(y)==len(x),p
            for win,(a,b) in enumerate(windows,1):
                add(f"{prefix}-V{win:02d}",p,a,b,kind,group,t,win,
                    originals[group,win],ears[group,win],samples=y)
    diag = base/"06-diagnosis"
    for n,stem in enumerate(ADDED,4):
        for win in [3,4]:
            index=6,win
            row=add(f"G06-T{n:02d}-W{win:02d}",diag/(stem+".wav"),*CUTS[6][win-1],
                    "later",6,n,win,originals[index],ears[index],note=stem)
            by_window[index].append(row)
    for n,(label,stem,windows) in enumerate(STAGES):
        for win,(a,b) in enumerate(windows,3):
            key=f"D{win}-{label}"
            row=add(key,diag/(stem+".wav"),a,b,"stage",6,n,win,f"D{win}-jp",note=label)
            if n>0:
                by_window[6,win].append(row)
    for win,label,a,b in RAW:
        row=add(f"D{win}-raw_{label}",diag/"source-tts.wav",a,b,"raw",6,-1,win,
                f"D{win}-jp",note=label)
        by_window[6,win].append(row)
    keys={r["id"] for r in rows}
    assert len(keys)==len(rows) and all(r["ref_id"] in keys for r in rows)
    protocol=dict(sr=MODEL_SR,format="float32 mono",gain="rms -26.02 dBFS capped at peak 0.80",
                  channel="3 dB near-ear threshold from matching original only, otherwise mid. Full clips use mid.",
                  cuts=CUTS,controls=CONTROLS,seed=seed,missing_stems=missing,
                  script_sha256=sha(Path(__file__)))
    identity=digest([protocol, [{k:v for k,v in r.items() if k not in ("path","source")} for r in rows]])
    write(dest/"manifest.json",dict(version=1,fingerprint=identity,protocol=protocol,items=rows))
    rng=random.Random(seed)
    masked={}
    sessions=[]
    for (group,win),items in by_window.items():
        code=f"G{group:02d}W{win:02d}"
        ref,*variants=items
        rng.shuffle(variants)
        targets=[]
        for j,it in enumerate(variants):
            token=f"{code}{chr(65+j)}"
            masked[token]=it["id"]
            targets.append(token)
            write_wav(dest/"anonymous"/(token+".wav"),sf.read(it["path"],dtype="float32")[0])
        write_wav(dest/"anonymous"/(code+"0.wav"),sf.read(ref["path"],dtype="float32")[0])
        sessions.append(dict(ref=code+"0",targets=targets))
    write(dest/"key.json",dict(fingerprint=identity,keys=masked))
    write(dest/"sheets.json",dict(fingerprint=identity,sessions=sessions))
    print(identity,len(rows),"model inputs,",len(masked),"masked trials. No dry source for",missing)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release",type=Path,required=True)
    parser.add_argument("--archive",type=Path,default=ROOT/".tmp/speech-only-v2")
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--seed",type=int,default=791353)
    a=parser.parse_args()
    build(a.release,a.archive,a.out,a.seed)


if __name__=="__main__":
    main()
