"""Synthetic-only tests. Set ASMR_LISTEN_PLAYWRIGHT to playwright-core and
ASMR_LISTEN_BROWSER to a Chrome executable for the offline file:// browser test.
"""

import base64
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess

import numpy as np
import pytest
import soundfile as sf

from scripts import asmr_blind_listen as blind


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
    return path


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def synthetic(root, count=36, *, target="zh", seconds=0.23):
    rng = np.random.default_rng(708)
    refs, renders = [], []
    run = root / "report"
    run.mkdir(parents=True)
    for i in range(count):
        ident = f"private-{i:03}"
        rate = 16000 if i % 2 else 24000
        frames = int(seconds * rate)
        t = np.arange(frames) / rate
        s = (0.1 * np.sin(2 * np.pi * (280 + i * 10) * t)).astype("float32")
        a = np.column_stack((s, s * 0.3)) if i % 3 else s
        b = a.copy()
        b[len(t) // 4 : len(t) // 2] = rng.uniform(-0.12, 0.12, b[len(t) // 4 : len(t) // 2].shape)
        source = root / f"author-name-{i}.wav"
        dest = run / f"experiment-title-{i}.wav"
        sf.write(source, a, rate, subtype="PCM_24" if i % 2 else "FLOAT")
        sf.write(dest, b, rate, subtype="FLOAT")
        refs.append(
            dict(
                id=ident,
                path=source.name,
                language="ja",
                author="Hidden Artist",
                sha256=blind.digest(source),
            )
        )
        renders.append(
            dict(id=ident, status="complete", output=dest.name, transcript="DO NOT LEAK")
        )
    m = write(root / "manifest.json", {"items": refs})
    r = write(
        run / "report.json",
        {"items": renders, "config": {"target": target}} if target else {"items": renders},
    )
    return m, r


def unpack(path):
    text = path.read_text(encoding="ascii")
    parts = re.fullmatch(r"window.listenPacket=\[(\d+),(\d+),(\d+),'([A-Za-z0-9+/=]+)'\];\n", text)
    rate, n, c = map(int, parts.groups()[:3])
    raw = gzip.decompress(base64.b64decode(parts.group(4)))
    planes = np.frombuffer(raw, np.uint8).reshape(4, -1)
    bits = planes.T.copy().view("<u4").reshape(2, c, n)
    bits[1] ^= bits[0]
    return rate, bits.view("<f4").transpose(0, 2, 1)


def test_all_36_pairs_bit_exact_deterministic_and_blind(tmp_path, capsys):
    manifest, report = synthetic(tmp_path, target=None)
    manifest.with_suffix(".sha256").write_text(blind.digest(manifest) + "  manifest.json\n")
    out = tmp_path / "bundle"
    out.mkdir()
    blind.main(
        ["--manifest", str(manifest), "--results", str(report), "--out", str(out), "--seed", "700"]
    )
    assert json.loads(capsys.readouterr().out)["pairs"] == 36
    key = read(out / "key.json")
    assert key["target"] == "zh"
    ids = [row["id"] for row in key["items"]]
    assert len(ids) == len(set(ids)) == len(list((out / "audio").iterdir())) == 36
    assert sorted(ids) != ids
    assert sum(row["reference"] == "A" for row in key["items"]) == 18
    page = (out / "Listen.html").read_text(encoding="utf8")
    for marker in (
        "private-",
        "author-name-",
        "experiment-title-",
        "Hidden Artist",
        "DO NOT LEAK",
        "source_sha256",
        "results_sha256",
        "fallback_reason:",
        "http://",
        "https://",
    ):
        assert marker not in page
    for row in key["items"]:
        i = int(row["id"].split("-")[1])
        rate, both = unpack(out / "audio" / f"{row['pair']}.js")
        original, sr = sf.read(tmp_path / f"author-name-{i}.wav", always_2d=True, dtype="float32")
        rendered, sr2 = sf.read(
            report.parent / f"experiment-title-{i}.wav", always_2d=True, dtype="float32"
        )
        index = 0 if row["reference"] == "A" else 1
        assert sr == sr2 == rate == row["sample_rate"]
        np.testing.assert_array_equal(original, both[index])
        np.testing.assert_array_equal(rendered, both[1 - index])
    replay = tmp_path / "replay"
    blind.package(manifest, report, replay, 700)
    assert {p.relative_to(out): blind.digest(p) for p in out.rglob("*") if p.is_file()} == {
        p.relative_to(replay): blind.digest(p) for p in replay.rglob("*") if p.is_file()
    }
    other = tmp_path / "other"
    blind.package(manifest, report, other, 701)
    assert [it["id"] for it in read(other / "key.json")["items"]] != ids


def test_fallbacks_retained_and_revealed_without_false_positives(tmp_path):
    manifest, report = synthetic(tmp_path, 12, target="en")
    data = read(report)
    rows = data["items"]
    rows[0]["status"] = "failed"
    rows[1]["output"] = None
    rows[2]["output"] = "missing.wav"
    (report.parent / rows[3]["output"]).write_text("not wave")
    sf.write(report.parent / rows[4]["output"], np.zeros(100), 16000)
    rows[5]["status"] = "no_speech"
    rows[6]["status"] = "partial"
    rows[7]["status"] = "review"
    shutil.copyfile(tmp_path / "author-name-8.wav", report.parent / rows[8]["output"])
    rows.pop()
    write(report, data)
    out = tmp_path / "listen"
    assert blind.package(manifest, report, out, 7)["fallbacks"] == 6
    key = read(out / "key.json")
    assert len(key["items"]) == 12
    assert key["target"] == "en"
    expected = {
        0: "failed",
        1: "absent",
        2: "file_missing",
        3: "unreadable",
        4: "unaligned",
        11: "unreported",
    }
    votes = []
    for row in key["items"]:
        i = int(row["id"].split("-")[1])
        assert row["fallback_reason"] == expected.get(i)
        if i in expected:
            assert row["reference"] == "both" and row["output_sha256"] is None
            _, pair = unpack(out / "audio" / f"{row['pair']}.js")
            np.testing.assert_array_equal(pair[0], pair[1])
        votes.append(
            dict(
                pair=row["pair"], side="B" if row["reference"] == "A" else "A", after_reveal=i == 9
            )
        )
    export = {
        "schema": blind.SCHEMA,
        "bundle": key["bundle"],
        "target": key["target"],
        "items": votes,
    }
    ratings = write(tmp_path / "votes.json", export)
    joined = tmp_path / "joined.json"
    blind.main(["--key", str(out / "key.json"), "--ratings", str(ratings), "--out", str(joined)])
    results = read(joined)["items"]
    assert len(results) == 12
    assert {r["id"] for r in results if r["changed_complete_output"]} == {
        "private-009",
        "private-010",
    }
    assert {r["id"] for r in results if r["correct_blind_identification"]} == {"private-010"}
    export["bundle"] = "other"
    write(ratings, export)
    with pytest.raises(ValueError, match="same listening"):
        blind.join_ratings(out / "key.json", ratings, tmp_path / "other.json")


@pytest.mark.parametrize(
    "reason", ["bad hash", "extra id", "duplicate", "escape", "seal", "existing"]
)
def test_reject_inconsistent_or_unsafe_input(tmp_path, reason):
    manifest, report = synthetic(tmp_path, 2)
    data = read(report)
    out = tmp_path / "listen"
    if reason == "duplicate":
        data["items"].append(data["items"][0])
    elif reason == "extra id":
        data["items"][0]["id"] = "other"
    elif reason == "escape":
        data["items"][0]["output"] = "../private.wav"
    elif reason == "seal":
        manifest.with_suffix(".sha256").write_text("tampered")
    elif reason == "bad hash":
        (tmp_path / "author-name-0.wav").write_bytes(b"tampered")
    else:
        out.mkdir()
        (out / "existing").write_text("keep")
    write(report, data)
    with pytest.raises(ValueError):
        blind.package(manifest, report, out, 5)
    assert not list(tmp_path.glob(".listen-*"))
    if reason == "existing":
        assert (out / "existing").read_text() == "keep"
    else:
        assert not out.exists()


BROWSER = r"""
const assert=require("node:assert/strict"), fs=require("node:fs");
const path=require("node:path"), {pathToFileURL}=require("node:url");
const {chromium}=require(process.env.ASMR_LISTEN_PLAYWRIGHT||"playwright-core");
(async()=>{
  const root=process.argv[2], pagePath=path.join(root,"Listen.html"), keyPath=path.join(root,"key.json");
  const browser=await chromium.launch({executablePath:process.env.ASMR_LISTEN_BROWSER,downloadsPath:path.join(root,"downloads"),
      headless:true,args:["--disable-background-networking","--mute-audio","--disable-component-update"]});
  try{
    const context=await browser.newContext({acceptDownloads:true,offline:true,viewport:{width:1150,height:880}});
    const page=await context.newPage();
    page.setDefaultTimeout(9000);
    const errors=[],requests=[];
    page.on("pageerror",e=>errors.push(String(e)));
    page.on("request",r=>requests.push(r.url()));
    await page.goto(pathToFileURL(pagePath).href);
    const ready=n=>page.waitForFunction(n=>index===n&&!document.getElementById("controls").disabled,n);
    await ready(1);
    assert.equal(await page.locator("[data-pair]").count(),36);
    assert.equal(requests.filter(s=>s.endsWith(".js")).length,1);
    assert.ok((await page.locator("#guide").innerText()).includes("英语"));
    const pcm=await page.evaluate(async()=>Promise.all(buffers.map(async b=>{
      const data=new Float32Array(b.length*b.numberOfChannels);
      for(let c=0;c<b.numberOfChannels;c++)data.set(b.getChannelData(c),c*b.length);
      const hash=await crypto.subtle.digest("SHA-256",data);
      return Array.from(new Uint8Array(hash),x=>x.toString(16).padStart(2,"0")).join("");
    })));
    const view=process.env.ASMR_LISTEN_PREVIEW;
    if(view)await page.screenshot({path:path.join(view,"desktop.png"),fullPage:true});
    await page.click("#play");
    await page.waitForFunction(()=>nodes.length===2 && time()>.025);
    await page.evaluate(()=>{window.originalNodes=Array.from(nodes);});
    await page.click("#sideB");
    await page.waitForFunction(()=>gains[0].gain.value<.001 && gains[1].gain.value>.999);
    assert.ok(await page.evaluate(()=>originalNodes.every((x,i)=>x===nodes[i])&&side===1));
    await page.click("#play");
    const setRange=(id,value)=>page.evaluate(([id,value])=>{
        const el=document.getElementById(id);el.value=value;el.dispatchEvent(new Event("input"));
    },[id,value]);
    await setRange("volume","32");
    assert.equal(await page.locator("#amount").innerText(),"32%");
    await setRange("seek",".25");await page.click("#markIn");
    await setRange("seek",".68");await page.click("#markOut");
    await page.click("#play");
    await page.waitForFunction(()=>ctx.currentTime-startTime>.5);
    assert.ok(await page.evaluate(()=>nodes.length===2 && nodes.every(x=>x.loop&&x.loopStart===.25&&x.loopEnd===.68)
       && time()>=.25 && time()<.68));
    await page.selectOption("#loop","all");
    await page.waitForFunction(()=>nodes.length===2&&nodes[0].loopStart===0&&nodes[0].loopEnd===duration);
    await page.keyboard.press("a");
    await page.click("#sideA");
    assert.equal(await page.locator("#sideA").getAttribute("aria-pressed"),"true");
    await page.click("#play");
    for(const [name,v] of Object.entries({side:"B",naturalness:4,voice:3,clarity:5,triggers:"na",electric:"clear"})){
      await page.click('[data-name="'+name+'"][data-value="'+v+'"]');
    }
    await page.fill("#notes","第 1 秒有些沙");
    assert.equal(await page.locator("#progressText").innerText(),"已评 1 / 36");
    await page.click("#advance");await ready(2);
    await page.evaluate(()=>{load(3);load(4);load(6);});
    await ready(6);
    assert.equal(await page.evaluate(()=>buffers.length),2);
    assert.equal(await page.locator("#notes").inputValue(),"");
    await page.reload();await ready(1);
    assert.equal(await page.locator("#notes").inputValue(),"第 1 秒有些沙");
    const download=page.waitForEvent("download");
    await page.click("#export");
    await (await download).saveAs(path.join(root,"anonymous.json"));
    assert.equal(await page.isVisible("#map"),false);
    const wrong={name:"wrong.json",mimeType:"application/json",buffer:Buffer.from("{}")};
    await page.setInputFiles("#keyFile",wrong);
    await page.waitForFunction(()=>document.getElementById("notice").textContent.includes("不匹配"));
    assert.equal(await page.isVisible("#map"),false);
    assert.ok(!requests.some(url=>url.includes("key.json")));
    await page.setInputFiles("#keyFile",keyPath);
    await page.waitForSelector("#map",{state:"visible"});
    const key=JSON.parse(fs.readFileSync(keyPath,"utf8"));
    assert.ok((await page.locator("#map").innerText()).includes(key.items[0].id));
    await page.fill("#notes","修改");
    assert.equal(await page.evaluate(()=>current().after_reveal),true);
    await page.emulateMedia({colorScheme:"dark"});
    await page.setViewportSize({width:320,height:800});
    assert.ok(await page.evaluate(()=>document.body.scrollWidth<=innerWidth));
    if(view)await page.screenshot({path:path.join(view,"mobile.png"),fullPage:true});
    assert.ok(requests.every(url=>url.startsWith("file:")));
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify(pcm));
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
"""


def test_file_browser_offline(tmp_path):
    browser = os.environ.get("ASMR_LISTEN_BROWSER")
    if not shutil.which("node") or not browser:
        pytest.skip("Provide node, playwright-core and ASMR_LISTEN_BROWSER for the offline UI test")
    manifest, report = synthetic(tmp_path, target="en", seconds=2.0)
    out = tmp_path / "离线听感"
    blind.package(manifest, report, out, 19)
    smoke = subprocess.run(
        ["node", "-", str(out)],
        input=BROWSER,
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=60,
    )
    assert smoke.returncode == 0, smoke.stderr
    _, pcm = unpack(out / "audio/1.js")
    assert json.loads(smoke.stdout) == [hashlib.sha256(row.T.tobytes()).hexdigest() for row in pcm]
    votes = read(out / "anonymous.json")
    assert len(votes["items"]) == 36
    assert votes["items"][0] == dict(
        pair=1,
        side="B",
        naturalness=4,
        voice=3,
        clarity=5,
        triggers="na",
        electric="clear",
        notes="第 1 秒有些沙",
        after_reveal=False,
    )
    assert not votes["revealed"]
    assert all(
        s not in json.dumps(votes)
        for s in ("private-", "failed", "reference", "status", "source_sha256")
    )
    joined = tmp_path / "joined.json"
    blind.join_ratings(out / "key.json", out / "anonymous.json", joined)
    assert len(read(joined)["items"]) == 36
