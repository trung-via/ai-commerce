"""Selective CLI invocation adapters, not AIOS Runtime, Kernel, or Publisher.

Command layouts were adapted from pinned AIOS codex_adapter/antigravity_adapter.
AGY flag support must be confirmed against the user's installed CLI version.
"""
from __future__ import annotations

from pathlib import Path

from .profile import ExecutorSelection


def command_for(selection: ExecutorSelection, repo: Path, instruction: str,
                *, codex_bin: str = "codex", antigravity_bin: str = "agy",
                codex_windows_sandbox: str | None = None,
                antigravity_evidence_dir: Path | None = None,
                reasoning_artifact: bool = False) -> tuple[list[str], str | None]:
    """Return argv and optional stdin; no shell and no silent alternative provider.

    Only the EF02 Windows Service caller opts into MXC. Manual EF01 remains
    unchanged, and Antigravity never receives Codex-specific sandbox flags.
    Explicit opt-in reasoning_artifact uses read-only / planning+sandbox flags
    and never falls back to workspace-write or accept-edits.
    """
    if type(reasoning_artifact) is not bool:
        raise ValueError("UNSUPPORTED_EXECUTION_MODE")
    if codex_windows_sandbox not in (None, "mxc"):
        raise ValueError("UNSUPPORTED_CODEX_WINDOWS_SANDBOX")
    if codex_windows_sandbox is not None and selection.executor != "codex":
        raise ValueError("CODEX_SANDBOX_WITH_NON_CODEX_EXECUTOR")
    if antigravity_evidence_dir is not None and selection.executor != "antigravity":
        raise ValueError("AGY_EVIDENCE_WITH_NON_AGY_EXECUTOR")
    if selection.executor == "codex":
        mxc_override = ["-c", "windows.sandbox=mxc"] if codex_windows_sandbox == "mxc" else []
        sandbox = "read-only" if reasoning_artifact else "workspace-write"
        return [
            codex_bin, *mxc_override, "exec", "--cd", str(repo), "-m", selection.model,
            "-c", f'model_reasoning_effort="{selection.effort}"',
            "--sandbox", sandbox, "--color", "never", "--json", "-",
        ], instruction
    if selection.executor != "antigravity":
        raise ValueError("UNSUPPORTED_EXECUTOR")
    # The EF02 evidence directory is outside the temporary worktree. In headless
    # AGY, reading such an unregistered directory can require an interactive
    # read_file approval (impossible in --print mode). Add ONLY this attempt's
    # evidence directory as a workspace root; never allow every file or command.
    evidence_args: list[str] = []
    if antigravity_evidence_dir is not None:
        evidence = Path(antigravity_evidence_dir).resolve(strict=True)
        if not evidence.is_dir() or not (evidence / "instruction.txt").is_file():
            raise ValueError("AGY_EVIDENCE_DIR_NOT_PREPARED")
        evidence_args = ["--add-dir", str(evidence)]
    # AGY 1.5.27 exposes effort-qualified model identifiers. Keep the exact
    # requested identifier and avoid a second, conflicting effort selector.
    # Legacy unqualified identifiers retain their original argv.
    model_prefix, _, embedded_effort = selection.model.rpartition("-")
    effort_args = ["--effort", selection.effort]
    if model_prefix and embedded_effort in ("none", "low", "medium", "high", "xhigh", "max"):
        if embedded_effort != selection.effort:
            raise ValueError("AGY_MODEL_EFFORT_MISMATCH")
        effort_args = []
    mode_args = ["--mode", "plan", "--sandbox"] if reasoning_artifact else ["--mode", "accept-edits"]
    # Put the source repo LAST among workspace roots. In #837 AGY used the
    # final (agy_input) root as its command cwd, outside the Git worktree.
    # The input mirror remains accessible but must not be the working tree.
    return [
        antigravity_bin, "--print", instruction, *evidence_args,
        "--add-dir", str(repo), "--model", selection.model, *effort_args,
        *mode_args, "--disable-slash-commands", "--output-format", "json",
    ], None
