"""Benchmark-only diagnostics of the exact MT-01 HostOps test."""
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

NODEID = ("tests/test_hostops_personal.py::PersonalCdp9444ConfigRegistryTests"
          "::test_protected_registry_sanitizer_runtime_positive_and_negative")
SOURCE = "a9a324e2955862683b052665dce7560699356501"
TREE = "dd1237aa03a20440200065f08bc1192fa414ad12"
RUN = subprocess.run

def traced():
    def measure(args, *pos, **kw):
        if (not isinstance(args, (list, tuple)) or len(args) != 5
            or args[1] != "-e" or "VERIFIED_REGISTRY_CASES=" not in str(args[2])):
            return RUN(args, *pos, **kw)
        assert kw["timeout"] == 30
        env = dict(kw["env"])
        trace = Path(env["RUNNER_TEMP"]) / "hostops-probe.trace"
        env["HOSTOPS_PROBE_TRACE_ONLY"] = str(trace)
        js = args[2]
        for old, new in (
            ("const cases = ", """const fd = fs.openSync(process.env.HOSTOPS_PROBE_TRACE_ONLY,'a');
const mark = (s) => fs.writeSync(fd, s + ' ' + process.hrtime.bigint() + '\\n');
mark('node_started');
const cases = """),
            ("    const receiptPath", "    mark('case_start ' + item.name);\n    const receiptPath"),
            ("    const comments", "    mark('fixture_ready ' + item.name);\n    const comments"),
            ("    assert.strictEqual(comments.length", "    mark('sanitizer_returned ' + item.name);\n    assert.strictEqual(comments.length"),
            ("  process.stdout.write", "  mark('all_assertions_passed');\n  process.stdout.write"),
        ):
            assert js.count(old) == 1, old
            js = js.replace(old, new)
        start = time.perf_counter()
        try:
            return RUN([*args[:2], js, *args[3:]], *pos, **{**kw, "env": env})
        finally:
            print("NODE_TRACE " + json.dumps({"seconds": round(time.perf_counter()-start, 5),
                  "marks": trace.read_text(encoding="utf-8").splitlines() if trace.is_file() else []}),
                  flush=True)

    import pytest
    subprocess.run = measure
    try:
        return int(pytest.main(["-q", "-s", NODEID]))
    finally:
        subprocess.run = RUN

def parent():
    root = Path.cwd()
    assert subprocess.check_output(["git","rev-parse","HEAD"], text=True).strip() == SOURCE
    assert subprocess.check_output(["git","rev-parse","HEAD^{tree}"], text=True).strip() == TREE
    result = root.parent / "result"
    result.mkdir(exist_ok=True)
    launcher = str(Path(__file__).resolve())
    env = dict(os.environ, GITHUB_SHA=SOURCE, GITHUB_WORKSPACE=str(root))
    node = shutil.which("node")
    assert node, "Node missing"
    start = time.perf_counter()
    version = subprocess.check_output([node, "--version"], text=True, timeout=30).strip()
    print("PROBE_ENV", json.dumps({"node": version,"startup_s": time.perf_counter()-start,
          "image":env.get("ImageVersion"),"runner":env.get("RUNNER_NAME"),
          "run":env.get("GITHUB_RUN_ID"),"attempt":env.get("GITHUB_RUN_ATTEMPT"),
          "source":SOURCE,"tree":TREE}), flush=True)

    def single(label):
        start = time.perf_counter()
        cmd = [sys.executable, launcher, "trace"] if label != "control" else [
              sys.executable,"-m","pytest","-q","-s",NODEID]
        with tempfile.TemporaryDirectory() as parent_temp:
            child_env = dict(env, TEMP=parent_temp, TMP=parent_temp, PYTHONUNBUFFERED="1")
            with (result / (label+".log")).open("wb") as f:
                try:
                    code = RUN(cmd, env=child_env, stdout=f, stderr=subprocess.STDOUT,
                               timeout=100).returncode
                except subprocess.TimeoutExpired:
                    code = 124
        log = (result / (label+".log")).read_text(encoding="utf-8", errors="replace")
        if code == 0 and ("1 passed" not in log or (label != "control" and "all_assertions_passed" not in log)):
            code = 2
        data = {"trial":label,"exit_code":code,"seconds":round(time.perf_counter()-start,5)}
        (result / (label+".json")).write_text(json.dumps(data), encoding="utf-8")
        print("HOSTOPS_PROBE "+json.dumps(data), flush=True)
        for line in (result / (label+".log")).read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("NODE_TRACE"):
                print(label+" "+line, flush=True)
        return code

    outcomes = [single("control"), single("isolated1"), single("isolated2")]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        outcomes.extend(pool.map(single, ("overlap1","overlap2","overlap3","overlap4")))
    return int(any(outcomes))

if __name__ == "__main__":
    sys.exit(traced() if sys.argv[1:] == ["trace"] else parent())
