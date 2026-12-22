"""Isolated attended entry for the exact installed independent grader release."""
import hashlib
import importlib.machinery
import json
import os
from pathlib import Path
import sys


def main():
    try:
        if (os.name != "nt" or (len(sys.argv) != 1 and sys.argv[1:] != ["setup"]) or not sys.flags.isolated or not sys.flags.no_site
                or not sys.dont_write_bytecode or sys.stdin is None or not sys.stdin.isatty()
                or any(os.environ.get(k) for k in ("CI","GITHUB_ACTIONS","GITHUB_RUN_ID","GITHUB_EVENT_PATH"))
                or any(n == "ai_commerce" or n.startswith("ai_commerce.") for n in sys.modules)):
            raise ValueError
        src = Path(__file__).resolve(strict=True).parents[2]
        common = Path(os.environ["ProgramData"]) / "AI-Commerce-Training" / "HT-PILOT-REAL-01"
        if src != common / "release" / "src" or common.resolve(strict=True) != common:
            raise ValueError
        marker = src.parent / "source.enrolled"
        if marker.resolve(strict=True) != marker or getattr(marker.lstat(),"st_file_attributes",0) & 0x400:
            raise ValueError
        with marker.open("rb") as stream:
            serialized = stream.read(257)
        if not 0 < len(serialized) <= 256:
            raise ValueError
        expected = json.loads(serialized)
        if (type(expected) is not dict or set(expected) != {"source_sha","source_digest"}
                or json.dumps(expected,sort_keys=True,separators=(",",":")).encode("ascii") != serialized):
            raise ValueError
        files = {}
        for file in (src / "ai_commerce").rglob("*.py"):
            if len(files) >= 4096 or any(getattr(x.lstat(),"st_file_attributes",0) & 0x400
                                        for x in (file,*file.parents)):
                raise ValueError
            files[file.relative_to(src).as_posix()] = file.read_bytes()
        manifest = [[name,hashlib.sha256(data).hexdigest()] for name,data in sorted(files.items())]
        digest = hashlib.sha256(json.dumps(manifest,separators=(",", ":")).encode("ascii")).hexdigest()
        if not files or digest != expected["source_digest"] or not src.is_absolute():
            raise ValueError
        deps = Path(sys.base_prefix) / "Lib" / "site-packages"
        if not deps.is_dir():
            raise ValueError
        loader = importlib.machinery.SourceFileLoader
        original = loader.get_code

        def get_code(self, fullname):
            if fullname == "ai_commerce" or fullname.startswith("ai_commerce."):
                return self.source_to_code(files[Path(self.path).relative_to(src).as_posix()], self.path)
            return original(self, fullname)

        loader.get_code = get_code
        try:
            sys.path[:0] = [str(src),str(deps)]
            from ai_commerce.learning.training_operator_grader_role import enroll_attended_grader, run_enrolled_grader
            pins = {"source_sha":expected["source_sha"],"source_digest":digest}
            if sys.argv[1:] == ["setup"]:
                enroll_attended_grader(bootstrap=pins,installed_root=src.parent)
            run_enrolled_grader(bootstrap=pins,installed_root=src.parent,image=Path(sys._base_executable))
        finally:
            loader.get_code = original
        return 0
    except Exception:
        print('{"status":"HOLD","code":"TRAINING_GRADER_ENROLLMENT_UNVERIFIED"}')
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
