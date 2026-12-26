"""In-memory and small-file integration checks for the batch signal path."""
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from src.asmr_remake import common, runtime, workflow, timeline, translate
from src.asmr_remake.common import SR, load, save_audio, sha, sound, write
from src.asmr_remake.generate import delivery,tts_text


def tone(secs=1.8):
    t=np.arange(round(secs*SR),dtype=float)/SR
    x=.03*np.sin(2*np.pi*210*t)
    envelope=(np.abs(t-.84)<.275).astype(float)
    x=x*envelope
    return np.column_stack([x,.25*x]).astype('f')


def test_repeatable_wave(tmp_path):
    x=tone()
    save_audio(tmp_path/'a.wav',x)
    save_audio(tmp_path/'b.wav',x)
    assert sha(tmp_path/'a.wav')==sha(tmp_path/'b.wav')
    assert np.array_equal(sound(tmp_path/'a.wav'),x)
    assert sf.info(tmp_path/'a.wav').format=='WAV'
    save_audio(tmp_path/'a.wav',x[:,0])
    assert np.array_equal(sound(tmp_path/'a.wav',mono=True),x[:,0])
    with pytest.raises(ValueError):
        save_audio(tmp_path/'bad.wav',np.array([np.inf]))


def test_seal_input_guards(tmp_path):
    p=tmp_path/'take.wav'
    save_audio(p,tone())
    m=tmp_path/'clips.json'
    good=dict(id="okay",path=p.name,sha256=sha(p),language="ja")
    write(m,{"items":[good]})
    assert common.read_items(m)[0]["path"]==str(p)
    for changes in ({"id":"../take"},{"language":"xx"},{"sha256":"0"*64},{"id":"CON"},{"id":"LPT1"}):
        write(m,{"items":[dict(good,**changes)]})
        with pytest.raises(ValueError):
            common.read_items(m)
    write(m,{"items":[good,dict(good,id="Okay")]})
    with pytest.raises(ValueError):
        common.read_items(m)


def test_silence_and_overlength():
    assert not timeline.regions(np.zeros((SR,2)),{})
    with pytest.raises(ValueError):
        timeline.regions(np.ones(SR),{})
    y=tone()
    blocks=timeline.regions(y,{"words":[dict(start=0,end=.66,text=" Oui",confidence=.85)]})
    assert len(blocks)==1 and blocks[0]["whisper_text"]=="Oui"
    assert blocks[0]["start"]<=.58<blocks[0]["end"]
    z=np.tile(y[30000:49000],(32,1))
    result=timeline.regions(z,{})
    assert len(result)>1
    assert all(a["end"]<=b["start"] for a,b in zip(result,result[1:],strict=False))
    assert all(0<=r["start"]<=r["speech_start"]<r["speech_end"]<=r["end"]<=len(z)/SR for r in result)


def test_asr_agreement_does_not_turn_a_local_breath_into_a_word():
    r=timeline.regions(tone(),{})
    out=timeline.resolve(r,{}, {}, {r[0]["key"]:{"text":"OK."}},"en")
    assert out[0]["status"]=="protected" and not out[0]["source_text"]
    assert timeline.language_for("auto",{"language":"fr","text":"ici"}, {})=="fr"
    assert timeline.language_for("ja",{"language":"fr","text":"ici"}, {})=="ja"
    assert timeline.language_for("auto",{}, {}) is None
    assert timeline.agreement("Hi!","hi")==1.
    view={"words":[dict(text="un",start=.5,end=.7),dict(text="peu",start=.7,end=.8)]}
    split=timeline._project([dict(whisper_text='un'),dict(whisper_text='peu')],view,'fr')
    assert split==["un","peu"]


def test_voice_activity_is_evidence_and_not_a_hard_gate():
    r=timeline.regions(tone(),{"words":[dict(text="some unrelated title",start=.6,end=.9,confidence=.95)]})
    w={"text":"some unrelated title","vad":[],"source_vad":[]}
    v={k:{"text":"Oh","words":[dict(text="Oh",start=.0,end=.02)]} for k in ("one","two")}
    small={r[0]["key"]:{"text":"Oh"}}
    out=timeline.resolve(r,w,v,small,"en")[0]
    assert out["reason"]=="no_word_consensus" and out["status"]=="protected"
    assert out["source_text"]==""
    # Reliable text agreement can recover real whispered speech even with no VAD.
    v["one"]={"text":w["text"],"words":[dict(text=w["text"],start=.6,end=.9)]}
    out=timeline.resolve(r,w,v,small,"en")[0]
    assert out["source_text"]==w["text"] and out["status"]=="speech"
    assert timeline.agreement("ソワソワ","そわそわ")==1.
    assert timeline.agreement("キ","ぎ")<1.


def test_json_lines_numbering_and_speech():
    assert all(translate.budget(1,lang)>0 for lang in common.LANGUAGES)
    assert translate.units("「深呼吸」、嗯。","zh")==4
    assert translate.units("『ソーダ・水』、。","ja")==4
    assert translate.units("ＡＳＭＲ，轻语","zh")==3
    one=dict(text="Wait",key="a",speech_s=1.)
    two=dict(text="Listen",key="b",speech_s=.7)
    assert translate.decode('[1,"等一下","等等","soft"]',[one],'zh')[0]['short']=="等等"
    assert translate.decode('[1,"Wait","等一下","soft"]',[one],'zh')[0]["text"]=="等一下"
    lines='[1,"等一下","等等","guide"]\n[2,"听","听","calm"]'
    assert [r["key"] for r in translate.decode(lines,[one,two],"zh")]==["a","b"]
    with pytest.raises(ValueError):
        translate.decode(lines,[one],"zh")
    with pytest.raises(ValueError):
        translate.decode(lines.replace('[2','[3'),[one,two],"zh")
    with pytest.raises(ValueError):
        translate.decode('[1,"さあ","听","soft"]',[one],"zh")
    assert translate.decode('[1,"","","sound"]',[one],"zh")[0]["intent"]=="sound"
    assert translate.valid_text("bonjour","fr")
    assert not translate.valid_text("哎呀","fr")
    assert not translate.valid_text("(轻声)你好","zh")
    assert tts_text("还好吗？","zh")=="还好吗？"
    with pytest.raises(ValueError):
        tts_text("(noise)hi","en")
    assert "耳语" in delivery({"whisper_probability":.92,"voiced_ratio":.05},"soft",density=1.)


def simulate(self,stage,name,tasks):
    data={}
    for task in tasks:
        k=task["key"]
        if k=="broken":
            data[k]=dict(status="failed",seconds=.1,result={"exception":"mock"})
            continue
        result={}
        if stage=="isolate":
            save_audio(Path(task["output"]),sound(Path(task["source"])))
        elif stage=="whisper":
            result=dict(text="Hello",language="en",words=[dict(text=" Hello",start=.5,end=1.,confidence=.98)])
        elif stage=="recognize":
            result=dict(views={"voice":{"text":"Hello","language":"English","words":[dict(text="Hello",start=.5,end=1.)]}})
        elif stage=="localize":
            text="你好" if name=="check_mix" else "Hello"
            result=dict(views={r["key"]:{"text":text} for r in task["regions"]})
        elif stage=="translate":
            result=dict(lines=[dict(key=r["key"],text="你好",short="你好",budget=2,intent="soft")
                              for r in task["entries"]])
        elif stage=="generate":
            t=np.arange(22000)/SR
            y=.04*np.sin(2*np.pi*(190+60*t)*t)*np.hanning(len(t))
            y+=np.random.default_rng(709).normal(0,.003,len(t))
            save_audio(Path(task["output"]),y)
            result.update(file_sha256=sha(Path(task["output"])))
        elif stage=="verify":
            result=dict(views={r["key"]:{"text":"你好"} for r in task["files"]})
        else:
            raise AssertionError(stage)
        data[k]=dict(status="ok",seconds=.1,result=result)
    return data


def test_end_to_end_mock_and_silent_control(tmp_path,monkeypatch):
    x=tone()
    save_audio(tmp_path/'source.wav',x)
    save_audio(tmp_path/'silent.wav',np.zeros_like(x))
    path=tmp_path/'items.json'
    write(path,dict(items=[dict(id=i,path=f,language="en") for i,f in
            [("speaks","source.wav"),("silent","silent.wav"),("broken","source.wav")]]))
    monkeypatch.setattr(runtime.Jobs,"run",simulate)
    lock=dict(config=workflow.settings(variants=1,retries=0),fingerprint="dev")
    out=tmp_path/"mixed"
    report=workflow.run(path,out,lock)
    assert len(report["items"])==3
    speech,silent,broken=report["items"]
    assert speech["replaced"]==1 and speech["status"] in {"complete","review"}
    assert speech["outside_changed_frames"]==0 and speech["changed_frames"]>0
    assert silent["status"]=="no_speech" and silent["pass_through"]
    assert broken["status"]=="failed"
    assert load(out/"report.json")["summary"]["items_with_changes"]==1
    assert (out/"report.md").is_file()
    with pytest.raises(ValueError):
        workflow.run(path,out,lock)
    again=workflow.run(path,out,lock,resume=True)
    assert again["items"][0]["pcm_sha256"]==speech["pcm_sha256"]
    assert again["items"][0]["output_sha256"]==speech["output_sha256"]


def test_checkpoint_invalid_output_is_regenerated(tmp_path,monkeypatch):
    events=[]
    def fake_run(cmd,**kw):
        for item in load(Path(cmd[-1]))["tasks"]:
            path=Path(item["output"])
            events.append(item["key"])
            save_audio(path,tone())
            write(Path(item["record"]),dict(signature=item["signature"],status="ok",result={"file_sha256":sha(path)}))
        return type("Mock",(),{"returncode":0})()
    monkeypatch.setattr(runtime.subprocess,"run",fake_run)
    monkeypatch.setattr(runtime,"runtime",lambda stage:Path("python"))
    j=runtime.Jobs(tmp_path,workflow.settings(),"mock")
    dest=tmp_path/"out.wav"
    args=("generate","test",[dict(key="a",output=str(dest))])
    j.run(*args)
    j.run(*args)
    dest.write_bytes(b"truncated")
    j.run(*args)
    assert events==["a","a"]
    with pytest.raises(RuntimeError):
        j.run("generate","test",[dict(key="a",output=str(dest),seed=1001)])
