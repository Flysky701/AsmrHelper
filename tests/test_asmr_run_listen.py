from contextlib import nullcontext
from types import SimpleNamespace

import numpy as np
import pytest

from scripts.asmr_run_listen import build
from src.asmr_remake.common import SR, pcm_sha, save_audio, sha, write
from src.asmr_remake.generate import _warm_codec


def mock_run(folder, *, overrun=False, failed=False):
    src = np.zeros((SR,2), dtype="f")
    dest = src.copy()
    dest[30 if overrun else SR//3,1] = .5
    save_audio(folder/"in.wav",src)
    save_audio(folder/"out.wav",dest)
    key = sha(folder/"in.wav")
    write(folder/"run.json",dict(items=[dict(id="one",path="in.wav",language="en",sha256=key)]))
    item = dict(
        id="one", status="complete", input_sha256=key, source_pcm_sha256=pcm_sha(src),
        output="out.wav", output_sha256=sha(folder/"out.wav"), pcm_sha256=pcm_sha(dest),
        changed_frames=1, outside_changed_frames=0, reasons=[], replaced=1, regions=2, protected=1,
        cues=[dict(start=.2,end=.5,status="replaced",source_text="</script>"),dict(start=.5,end=.6,status="protected")],
    )
    if failed:
        item.update(output=None,status="failed",replaced=0,cues=[],protected=0,regions=0)
    write(folder/"report.json",dict(fingerprint="demo",items=[item],summary=dict(inputs=1)))


def test_player_keeps_all_versions_identical_time_and_escapes_data(tmp_path):
    a,b=tmp_path/"a",tmp_path/"b"
    mock_run(a)
    mock_run(b,failed=True)
    data=build([a,b],tmp_path/"out",["A","B"])
    first,second=data["items"][0]["versions"]
    assert first["regions"] == first["protected"] == first["replaced"] == 1
    assert second["missing"] and second["clip"] is None
    page=(tmp_path/"out/Listen.html").read_text("utf-8")
    assert page.count('type="application/octet-stream"') == 2
    assert r"\u003c/script>" in page and "/*DATA*/" not in page


def test_player_checks_waveform_independently(tmp_path):
    mock_run(tmp_path,overrun=True)
    with pytest.raises(ValueError, match="Unexpected audio"):
        build([tmp_path],tmp_path/"out")
    mock_run(tmp_path)
    (tmp_path/"out.wav").write_bytes(b"bad")
    with pytest.raises(ValueError,match="Invalid mix"):
        build([tmp_path],tmp_path/"out")


def test_warmup_uses_codec_only_and_never_uses_reference():
    log=[]
    def encode(x,rate):
        assert x.shape==(1,50) and np.count_nonzero(x)==0
        log.append(("in",rate))
        return x
    codec=SimpleNamespace(encode=encode,decode=lambda z:log.append(("out",len(z[0]))))
    model=SimpleNamespace(chunk_size=2,patch_size=5,device="cpu",audio_vae=codec,_encode_sample_rate=16000)
    fake=SimpleNamespace(inference_mode=nullcontext,zeros=lambda shape,device:np.zeros(shape))
    _warm_codec(fake,model)
    assert log==[("in",16000),("out",50)]*2


def test_model_notice_copy_is_verified_flat_and_escaped(tmp_path):
    from scripts.asmr_run_listen import _notices
    src, dest = tmp_path/"bundle", tmp_path/"out"
    src.mkdir()
    entries = {}
    for name in ("README.md", "DISCLAIMER", "LICENSE", "LICENSE_ZH.txt", "LICENSE_MODEL"):
        (src/name).write_text("test <audio> &", encoding="utf-8")
        entries[name] = sha(src/name)
    write(src/"sha256.json", entries)
    result = _notices(src, dest)
    assert "&lt;audio&gt; &amp;" in result and "notices/README.md" in result
    assert _notices(src, dest) == result
    assert all(sha(dest/name) == h for name,h in entries.items())
    (dest/"DISCLAIMER").write_text("local",encoding="utf-8")
    with pytest.raises(ValueError, match="already exists"):
        _notices(src, dest)
    write(src/"sha256.json", {**entries, "../x": ""})
    with pytest.raises(ValueError, match="Unsafe"):
        _notices(src, dest)
    write(src/"sha256.json", entries)
    (src/"LICENSE").write_text("modified", encoding="utf-8")
    with pytest.raises(ValueError, match="digest mismatch"):
        _notices(src, dest)
