"""Owner-terminal-only bootstrap for the exact A03 reader (run as a script)."""
import hashlib
import importlib.machinery
import json
import os
from pathlib import Path
import runpy
import sys


def main() -> int:
    # Like the installed Supervisor bootstrap, import only the exact pinned
    # Python source bytes, not files from user PYTHONPATH or stale .pyc.
    try:
        if (len(sys.argv) < 2 or sys.argv[1] not in ("read-a03-request", "inspect-a03-presend")
                or os.name != "nt" or not sys.flags.isolated or not sys.flags.no_site
                or not sys.dont_write_bytecode
                or any(os.environ.get(k) for k in ("CI", "GITHUB_ACTIONS", "GITHUB_RUN_ID", "GITHUB_EVENT_PATH"))
                or any(name == "ai_commerce" or name.startswith("ai_commerce.") for name in sys.modules)):
            raise ValueError("owner-only")
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\AI-Commerce\WakeHubSupervisor") as key:
            raw_run, kind = winreg.QueryValueEx(key, "Run")
        if kind != winreg.REG_SZ or type(raw_run) is not str or not 0 < len(raw_run) <= 2048:
            raise ValueError("Run unavailable")
        run = json.loads(raw_run)
        src = Path(__file__).resolve().parents[2]
        files = {p.relative_to(src).as_posix(): p.read_bytes()
                 for p in (src / "ai_commerce").rglob("*.py")}
        if not 0 < len(files) <= 4096:
            raise ValueError("source inventory")
        manifest = [[name, hashlib.sha256(raw).hexdigest()] for name, raw in sorted(files.items())]
        observed = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode("ascii")).hexdigest()
        if observed != run["source_digest"]:
            raise ValueError("source mismatch")
        dependencies = Path(sys.base_prefix) / "Lib" / "site-packages"
        if not dependencies.is_dir():
            raise ValueError("dependencies unavailable")
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        print(json.dumps({"status": "HOLD", "code": "A03_BRAIN_READER_BOOTSTRAP_UNVERIFIED"}))
        return 2

    loader = importlib.machinery.SourceFileLoader
    default_code = loader.get_code

    def pinned_code(self, fullname):
        if fullname == "ai_commerce" or fullname.startswith("ai_commerce."):
            name = Path(self.path).relative_to(src).as_posix()
            return self.source_to_code(files[name], self.path)
        return default_code(self, fullname)

    loader.get_code = pinned_code
    try:
        sys.path[:0] = [str(src), str(dependencies)]
        runpy.run_module(
            "ai_commerce.wakehub_runtime.__main__", run_name="__main__",
            init_globals={"_A03_READER_BOOTSTRAP": {"source_sha": run["source_sha"], "source_digest": observed}},
        )
    finally:
        loader.get_code = default_code
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
