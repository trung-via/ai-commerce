"""Run the historical checked test list on the exact historical tree. No merge proof."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

out = Path("result").resolve()
out.mkdir(exist_ok=True)
mode, = sys.argv[1:]
assert mode in {"serial", "0", "1"}
manifest = json.loads(Path(__file__).with_name("mt01_shard_ab.json").read_bytes())
repo = Path("tested").resolve()
assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip() == manifest["source_sha"]
assert os.name == "nt" and [len(c["files"]) for c in manifest["chunks"]] == [40, 14]
env = dict(os.environ, GITHUB_WORKSPACE=str(repo), GITHUB_SHA=manifest["source_sha"])
for i in ([0, 1] if mode == "serial" else [int(mode)]):
    chunk = manifest["chunks"][i]
    assert all((repo / f).is_file() and not (repo / f).is_symlink() for f in chunk["files"])
    xml = out / f"chunk-{i}.xml"
    start = time.perf_counter()
    subprocess.run([sys.executable, "-m", "pytest", *chunk["files"], "-q", "-n", "4", "--dist", "load",
                    "--junitxml=" + str(xml)], check=True, cwd=repo, env=env)
    elapsed = time.perf_counter() - start
    raw = xml.read_bytes()
    cases = list(ET.fromstring(raw).iter("testcase"))
    assert not any(t.find("failure") is not None or t.find("error") is not None for t in cases)
    ids = sorted((t.get("classname") + "::" + t.get("name"),
                  "skip" if t.find("skipped") is not None else "pass") for t in cases)
    digest = hashlib.sha256(json.dumps(ids, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
    assert len(ids) == len({n for n, _ in ids}) == chunk["count"]
    assert digest == chunk["ids_sha256"], "Case IDs or pass/skip status changed from historical run"
    report = dict(mode=mode, shard=i, seconds=elapsed, source_sha=manifest["source_sha"],
                  plan_sha256=manifest["plan_sha256"], cases=len(cases), ids_sha256=digest,
                  junit_sha256=hashlib.sha256(raw).hexdigest(),
                  runner=os.getenv("RUNNER_NAME"), image=os.getenv("ImageVersion"),
                  run=os.getenv("GITHUB_RUN_ID"), attempt=os.getenv("GITHUB_RUN_ATTEMPT"))
    (out / f"metrics-{i}.json").write_text(json.dumps(report, sort_keys=True), encoding="utf-8")
    print("PERF_AB " + json.dumps(report), flush=True)
