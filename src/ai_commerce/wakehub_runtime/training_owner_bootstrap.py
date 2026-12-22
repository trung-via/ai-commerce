"""Separate exact-source attended Owner bootstrap for exact local Training enrollment and START."""
import hashlib
import importlib.machinery
import json
import os
from pathlib import Path
import sys


def main():
    try:
        if (len(sys.argv) != 2 or sys.argv[1] not in ("provision-room-training", "prepare-room-training-admission", "accept-room-training-admission",
                                                         "prepare-training-start", "submit-training-start", "run-owner-local-grader")
                or os.name != "nt" or not sys.flags.isolated or not sys.flags.no_site
                or not sys.dont_write_bytecode or sys.stdin is None or not sys.stdin.isatty()
                or any(os.environ.get(k) for k in ("CI", "GITHUB_ACTIONS", "GITHUB_RUN_ID", "GITHUB_EVENT_PATH"))
                or any(n == "ai_commerce" or n.startswith("ai_commerce.") for n in sys.modules)):
            raise ValueError
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\AI-Commerce\WakeHubSupervisor") as key:
            raw, kind = winreg.QueryValueEx(key, "Run")
        if kind != winreg.REG_SZ or type(raw) is not str or not 0 < len(raw) <= 2048:
            raise ValueError
        run = json.loads(raw)
        src = Path(__file__).resolve(strict=True).parents[2]
        files = {}
        for path in (src / "ai_commerce").rglob("*.py"):
            if len(files) >= 4096 or any(
                    getattr(item.lstat(), "st_file_attributes", 0) & 0x400
                    for item in (path, *path.parents)):
                raise ValueError
            files[path.relative_to(src).as_posix()] = path.read_bytes()
        manifest = [[name, hashlib.sha256(data).hexdigest()] for name, data in sorted(files.items())]
        source_digest = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode("ascii")).hexdigest()
        if not files or source_digest != run["source_digest"]:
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
            sys.path[:0] = [str(src), str(deps)]
            pins = {"source_sha":run["source_sha"],"source_digest":source_digest}
            if sys.argv[1] == "run-owner-local-grader":
                from ai_commerce.learning.training_operator_grader_role import run_owner_local_grader
                run_owner_local_grader(bootstrap=pins,image=Path(sys._base_executable))
                result = b'{"status":"GRADER_ACTOR_FINISHED"}\n'
            else:
                from ai_commerce.learning.training_operator_owner import attended_owner_command
                result = attended_owner_command(pins, sys.argv[1],
                    release_files=files if sys.argv[1] == "provision-room-training" else None)
        finally:
            loader.get_code = original
        sys.stdout.buffer.write(result)
        sys.stdout.buffer.flush()
        return 0
    except Exception:
        # No traceback, paths, account, key or scope in the user-facing error.
        print('{"status":"HOLD","code":"TRAINING_ATTENDED_OWNER_COMMAND_UNVERIFIED"}')
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
