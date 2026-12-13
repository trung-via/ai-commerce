"""Generate a single local overview on explicit demand."""
import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import tempfile
import time

from .dashboard import MARKER, render
from .projection import Fact, project
from .readers import PLANS, github, local, roadmap, utc


def destination(repo, output, inputs):
    path = (output or repo / ".local/observability/overview.html").absolute()
    if (path.suffix.lower() != ".html" or path.is_symlink() or ":" in path.name
            or any(p.is_symlink() or getattr(p, "is_junction", lambda: False)()
                   for p in path.parents)):
        raise ValueError
    path = path.resolve()
    if any(part.lower() in {".git", ".agents", ".codex", ".github"} for part in path.parts):
        raise ValueError
    if path.is_relative_to(repo) and not path.is_relative_to(repo / ".local/observability"):
        raise ValueError
    for file in inputs:
        if file and (file.resolve() == path or (file.exists() and path.exists() and path.samefile(file))):
            raise ValueError
    if path.exists():
        if not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError
        with path.open("rb") as old:
            if old.read(len(MARKER)) != MARKER.encode("ascii"):
                raise ValueError
    return path


def add_arguments(parser):
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path)
    parser.add_argument("--format", choices=("html", "json"), default="html",
                        help="JSON writes one local observation to stdout, not a public receipt")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--open", action="store_true")
    stores = ("wakehub", "production", "pulse")
    for name in stores:
        parser.add_argument("--" + name, "--" + name + "-db", type=Path)
    

def _snapshot(args, repo):
    """One observation for both renderers; missing sources remain explicit."""
    plans = roadmap(repo)
    facts, coverage = ([], {"GitHub": "OFFLINE"}) if args.offline else github()
    for name in ("wakehub", "production", "pulse"):
        observed = utc(time.time())
        status, items = local(getattr(args, name), name, observed)
        limit = "≤41 rows per query" if name == "wakehub" else "≤200 observations"
        coverage[name] = f"{status} · {observed} · {limit}"
        facts.extend(items)
    return {"schema": "HOVOverview.v1", "projection": project(facts, utc(time.time())),
            "plans": plans, "coverage": coverage}


def _json_fact(value):
    if isinstance(value, Fact):
        return asdict(value)
    raise TypeError("Unexpected HOV observation type")


def run(args):
    stores = ("wakehub", "production", "pulse")
    try:
        repo = args.repo.resolve(strict=True)
        if not repo.is_dir():
            raise ValueError
        if args.format == "json":
            if args.output is not None or args.open:
                raise ValueError("JSON is stdout-only")
            print(json.dumps(_snapshot(args, repo), default=_json_fact,
                             ensure_ascii=True, allow_nan=False, separators=(",", ":")))
            return 0
        inputs = [getattr(args, k) for k in stores] + [repo / "docs/roadmap" / f for f in PLANS.values()]
        path = destination(repo, args.output, inputs)
        snapshot = _snapshot(args, repo)
        html = render(snapshot["projection"], snapshot["plans"], snapshot["coverage"])
        path.parent.mkdir(parents=True, exist_ok=True)
        scratch = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                scratch = Path(tmp.name)
                tmp.write(html.encode("utf-8"))
            destination(repo, path, inputs)
            os.replace(scratch, path)
        finally:
            if scratch is not None:
                scratch.unlink(missing_ok=True)
    except (ValueError, OSError, RuntimeError) as exc:
        raise ValueError("Invalid or unavailable observation. JSON is stdout-only (--format json); "
                         "HTML needs a dedicated file outside the repo or under .local/observability, "
                         "separate from all inputs.") from exc
    print(path)
    if args.open:
        import webbrowser
        webbrowser.open(path.as_uri())
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    args = parser.parse_args(argv)
    try:
        return run(args)
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
