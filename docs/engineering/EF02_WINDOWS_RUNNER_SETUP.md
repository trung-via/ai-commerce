# EF02 — Independent Windows runner setup

1. In repository trung-via/ai-commerce open Settings > Actions > Runners > New self-hosted runner > Windows x64. Follow GitHub-generated registration commands in a new directory such as C:\TOOL\ai-commerce-runner; never reuse the AIOS-Renew runner. Do not paste the temporary registration token into ChatGPT or Issues.
2. Add the custom label ai-commerce-ef02 during config.cmd; retain automatic self-hosted and Windows labels. Start run.cmd using the Windows login whose Codex and agy CLIs already work. A Windows service under another account might not inherit CLI logins.
3. Confirm runner Online, Python 3.11+, git, codex --version and agy --help from that same account.
4. Optional repository Actions variable EF02_HOST_SLOTS=2 (host slot cap, adjustable). For an explicitly trusted Brain GitHub bot add its real login to the repository variable EF02_BRAIN_ISSUERS. A JSON actor label alone never authorizes execution.
5. Create a GitHub Issue titled [EF02] followed by a task name. Use a pure JSON body following contracts/RemoteActionBatch.v1.schema.json, with source_sha exact current commit, per-action executor/model/effort, unique attempt IDs, allowed_paths, depends_on and verification_profile from .github/ef02/verify-profiles.json.
6. The issue event triggers .github/workflows/ef02-batch.yml on main. Alternatively go to Actions > EF02 Multi-Action remote engineering > Run workflow and supply issue_number. Hosted validation checks actual issuer first, then Windows executes.
7. Inspect issue feedback and the workflow artifact ef02-results-<run_id>-<attempt>. Missing runner, no result, claim without receipt or upload errors are not PASS. Do not retry the same claimed attempt; reconcile first.

Initial one-runner setup accepts multiple actions in one batch and runs independent actions in overlapping child processes, default two. Independent batches may queue. No automatic main merge, external media publishing, provider fallback or proactive ChatGPT wake.

## 2026-10-28 — Service installed on user's Windows machine

Observed from Human PowerShell screenshot: runner name `AI-COMMERCE-EF02-01` registered with label `ai-commerce-ef02`; service `actions.runner.trung-via-ai-commerce.AI-COMMERCE-EF02-01` installed, `State=Running`, `StartMode=Auto`, `StartName=.\\trung`. This does not independently establish GitHub Online, executor authentication or live remote batch execution.

### Zero-provider-cost runner preflight

Use Actions → **EF02 Windows Service preflight** → **Run workflow** on branch `main`. The job targets `[self-hosted, Windows, X64, ai-commerce-ef02]` and inspects the running service account's PATH and versions of Python, Git, PowerShell 7, Codex and presence of AGY. It does **not** invoke Codex/Antigravity models, register a batch or consume provider quota. Success shows `EF02_SERVICE_PREFLIGHT_PASS_NO_MODEL_CALL`; queued jobs mean the runner still needs connectivity or correct labels. Provider authentication and permissions remain separate live checks.


## 2026-10-29 — Human-adopted interactive runner for Codex Windows MXC

**Why:** GitHub Actions run 40815643432 in Windows service Session 0: direct MSI PowerShell and MXC CMD passed, but MXC MSI PowerShell and MXC pwsh both exited -1073741502 (0xC0000142). Run 40817245103 in interactive Windows login Session 1: the same MXC probes passed with exit 0. This A/B evidence favors interactive runner operation; it does NOT prove a complete Codex EF01-R Verify/Repair outcome.

**Operating decision (Human 2026-10-29):** AI Commerce runner registration AI-COMMERCE-EF02-01 runs through Windows Task Scheduler **only when the existing TRUMP-LAPTOP\TRUNG user is signed in**, instead of a Windows Service. AIOS-Renew, Python Complete Agent and Torrent TV services are out of scope. Preserve windows.sandbox=mxc; do not switch to danger-full-access or modify system security. The old AI Commerce Windows service remains installed but disabled while the interactive task is active. This intentionally sacrifices unattended execution before login / after logout.

**Installer and rollback:** See scripts/EF02-Interactive-Runner-Task.ps1, run in local Administrator PowerShell under the same account that owns AI Commerce runner. The installer creates interactive logon task AI-Commerce-EF02-Interactive with RunLevel Limited, no stored password, laptop battery-safe/long-lived options, one instance only and run.cmd in C:\TOOL\ai-commerce-runner. It records original service start mode/state in .ef02-interactive-runner-backup.json inside runner root, registers task first, stops/disables ONLY the AI Commerce service, starts task, confirms it stays running and restores the original service on installation error. It refuses mismatched accounts, missing run.cmd or an existing task.

Commands from the local folder containing the downloaded script:

    powershell -NoProfile -ExecutionPolicy Bypass -File .\EF02-Interactive-Runner-Task.ps1 -Mode Install
    powershell -NoProfile -ExecutionPolicy Bypass -File .\EF02-Interactive-Runner-Task.ps1 -Mode Status
    powershell -NoProfile -ExecutionPolicy Bypass -File .\EF02-Interactive-Runner-Task.ps1 -Mode Rollback

Do not run Task Scheduler and Windows Service with the same runner registration simultaneously. The other three runners are untouched. The scheduled task starts only after user login, stops on logout and does not prevent laptop sleep.

**Acceptance (after Human locally installs):** scheduled task state Running; AI Commerce Windows service Stopped and Disabled; GitHub runner Online. The historical EF02 Codex MSI Shell Probe (No Model) verified `SESSION_ID > 0` and exit 0 with expected markers for `direct_msi`, `mxc_cmd`, `mxc_msi` and `mxc_pwsh_alias`; retain its recorded A/B evidence above and below. That obsolete workflow is retired under #2741 WS-3 (2026-12-23), not a current dispatch requirement. Any new model conformance requires its own authorization and unique attempt; never reuse earlier claims or merge a probe candidate.


## 2026-10-29 — Hidden Session 1 runner (optional operational upgrade)

**Scope:** Stop accidental closure of the visible `cmd.exe` runner window. The **same single AI Commerce GitHub runner** handles both Codex and Antigravity; Task Scheduler does not select the executor. Windows Service stays Disabled. Does not modify AIOS, Python Agent or Torrent TV runners, Windows sandbox `mxc`, model settings or GitHub job contracts.

**Implementation:** `scripts/EF02-Hidden-Runner-Upgrade.ps1` stages a change to the existing `AI-Commerce-EF02-Interactive` Scheduled Task's action, from visible `cmd.exe /d /c run.cmd` to interactive-session `wscript.exe //B //Nologo EF02-Hidden-Runner.vbs`. The generated VBScript calls `%ComSpec% /d /c run.cmd` with WSH WindowStyle 0 (hidden) and synchronous wait (True). If the runner exits, it returns exit code 1 to activate the **existing** Task Scheduler RestartOnFailure policy (original 3 retries / 1 minute). This is **bounded restart**, not a 24/7 supervisor, and it cannot restart jobs after sign-out/Sleep or recover in-flight GitHub jobs with unknown side effects.

**Safe, non-disruptive stage:** Run in Windows Administrator PowerShell while logged in as the original runner user:

```powershell
$file = "$env:USERPROFILE\Downloads\EF02-Hidden-Runner-Upgrade.ps1"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File $file -Mode Install
powershell.exe -NoProfile -ExecutionPolicy Bypass -File $file -Mode Status
```

`Install` refuses unexpected task/service identity, non-interactive task logon, missing `run.cmd` or `wscript.exe`, duplicate backup/launcher, missing restart policy, or unexpected existing action. **Windows user validation compares SIDs, not display strings**: Task Scheduler can store local `TRUNG` while an elevated console reports `TRUMP-LAPTOP\TRUNG`; both are accepted only if Windows resolves them to the same SID. Different or unresolvable identities are rejected. The saved action backup also stores the account SID for rollback validation. It saves only the original action in `C:\TOOL\ai-commerce-runner\.ef02-hidden-runner-action-backup.json` before updating it. **It does not stop or restart any currently running task or worker**, so the hidden launcher will first take effect at the next task start/logon. The current visible CMD may remain until then. Do not close the current window during active jobs.

**Activation:** After verifying there are **no active GitHub Actions jobs**, the user may stop/start only `AI-Commerce-EF02-Interactive` in Task Scheduler, or simply sign out and sign in at a convenient time. Do **not** restart the task in the middle of a GitHub job. Then check `-Mode Status` for `HIDDEN_ACTION_CONFIGURED=True`, `HIDDEN_LAUNCHER_PROCESS=True`, `TASK_STATE=Running`, and `SERVICE_STATUS=Stopped`, `SERVICE_START_MODE=Disabled`, plus GitHub runner Online.

**Required acceptance:** After activating the hidden task, verify the task/process, disabled service and GitHub runner Online as described above; these observations do not themselves prove Windows MXC tool execution. The former no-model EF02 Codex MSI Shell Probe and its Session 1 A/B checks are historical evidence, not a workflow to rerun after its #2741 WS-3 retirement (2026-12-23). Do not claim a new production confirmation or invoke a paid model from this text. Antigravity uses the same task; it is not subject to Codex-only MXC flags.

**Rollback hidden mode (retains interactive runner):**

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File $file -Mode Rollback
```

This restores the original **visible** task action without killing the running instance. It does **not** re-enable the Windows Service. To restore the service instead, first rollback hidden mode, then follow `EF02-Interactive-Runner-Task.ps1 -Mode Rollback` in a separate maintenance window. The full rollback may recreate the original Session 0 Codex issue. Keep a copy of the installer file locally because the repository is currently private.

**Limitations:** Windows Script Host must be enabled. GUI visibility and process survival cannot be established from the repository or GitHub file write alone; evidence must come from laptop and no-model CI. A crash can still interrupt a running job and may exhaust 3 restarts; never blindly replay an EF02 claimed attempt.


## 2026-10-29 — Hidden Session 1 runner observed acceptance

**Environment and change boundary:** The user installed the SID-comparing version of
`scripts/EF02-Hidden-Runner-Upgrade.ps1` under the same signed-in
`TRUMP-LAPTOP\TRUNG` Windows account. The task action was staged as
`C:\WINDOWS\System32\wscript.exe`, with `HIDDEN_ACTION_CONFIGURED=True`,
`LOGON_TYPE=Interactive`, and original AI Commerce Windows Service
`Stopped / Disabled`. The preserved task restart policy was `RestartCount=3`,
`RestartInterval=PT1M`. Other existing runner services were not changed
by this upgrade.

**Important transition observation:** Staging the new action does **not** stop
the previously running visible `run.cmd` console. The old CMD remained open
until the user deliberately closed it. After the transition, a Status read
temporarily reported `HIDDEN_LAUNCHER_PROCESS=False`; the task's historical
`LastTaskResult=1` was observed. These observations by themselves are **not**
proof of a persistent hidden-runner fault. Do not conflate a scheduled task's
state/last exit code with a live `Runner.Listener.exe` process.

**Live process evidence (user-supplied Windows process listing):**

- Task Scheduler `AI-Commerce-EF02-Interactive`: `Running`.
- `wscript.exe` PID `11120` with argument
  `C:\TOOL\ai-commerce-runner\EF02-Hidden-Runner.vbs`.
- `cmd.exe` PID `19180`, **parent PID 11120**, invoking
  `C:\TOOL\ai-commerce-runner\run.cmd`.
- `Runner.Listener.exe` PID `18416`, **parent PID 19180**, executable
  `C:\TOOL\ai-commerce-runner\bin\Runner.Listener.exe`, `run`.

PIDs are transient evidence of this instance only, **not configuration constants**.

**GitHub independent acceptance:** Run
[40817245103 attempt 4](https://github.com/trung-via/ai-commerce/actions/runs/40817245103)
was queued during the transition, then **completed SUCCESS** after the
hidden-launcher process chain was observed. The job log reported
`SERVICE_ACCOUNT=trump-laptop\trung`, `SESSION_ID=1`,
`PWSH_RESOLVED=C:\Program Files\PowerShell\7\pwsh.exe`,
`direct_msi`, `mxc_cmd`, `mxc_msi`, `mxc_pwsh_alias`: all `EXIT=0`,
`MARKER=True`, `PASS=True`, followed by `PROBE_DONE_NO_MODEL`.
Therefore **hidden Session 1 runner connectivity and Codex MXC no-model
functionality are SATISFIED**. This attempt did not spend a model call.
Earlier live Codex (#74) and Antigravity (#76) EF01-R repair conformance
were proven on the interactive runner, not independently re-executed
against the hidden launcher; the shared runner topology is unchanged.

**Separate, currently unverified property:** `RestartCount=3`,
`RestartInterval=PT1M` are **configuration evidence only**. A deliberately
abnormal crash and subsequent Task Scheduler relaunch have **not** been
observed; label crash self-recovery `NOT_LIVE_VERIFIED`. No forced crash or
restart of the production runner is required just to close this optional
operational improvement. A restarted runner never implies that an interrupted
EF02 action is safe to replay; reconcile claim/evidence first.

**Operations:** Use
`powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\EF02-Hidden-Runner-Upgrade.ps1 -Mode Status`
from the retained local script for an advisory status summary. When diagnosing
an apparent discrepancy, observe the full process chain and/or GitHub no-model
job, not `HIDDEN_ACTION_CONFIGURED` alone. Preserve
`.ef02-hidden-runner-action-backup.json` for `-Mode Rollback` (this only
restores the visible task action; it does not enable the Windows Service).
Never run the Windows Service and interactive task for the same runner
registration concurrently. User sign-out/Sleep stops unattended processing.

**PR publication boundary:** The installer and this evidence are stored in
the PR branch. They do not imply a merge to `main`, installation on
other laptops, or crash recovery certification. Do not merge disposable
EF01-R probes from #74/#76.


## 2026-10-30 — Antigravity headless read_file permission preparation (Issue #97)

**Observed failure:** A11-03 in [EF02 Issue #97](https://github.com/trung-via/ai-commerce/issues/97), run [40920530455](https://github.com/trung-via/ai-commerce/actions/runs/40920530455), returned `EXECUTOR_PERMISSION_DENIED / HEADLESS_TOOL_PERMISSION_DENIED`. Provider stderr said `read_file` required an approval which `--print` headless could not prompt for, and the JSON response contained `denied_actions=[read_file]` even with process exit 0. There were **no code changes, candidate, or pytest results** for this attempt. The original denied target path is **not present** in the published JSON evidence; do not assert that any specific location caused it.

**Scoped source change:** EF01 already invokes `agy --print ... --add-dir <isolated worktree> --mode accept-edits`. The revised adapter also passes a second **repeatable** `--add-dir <this invocation's isolated agy_input mirror>` containing **copies** of `instruction.txt` and optional repair feedback; the runner-owned original evidence, provider boundaries, result hashes and logs stay **outside** this extra workspace root. The workspace root may allow Antigravity to write its disposable copy, which is why it must NEVER be the authoritative evidence directory. This is per-invocation directory scope, not `read_file(*)`, not `--dangerously-skip-permissions`, and grants no wildcard command/network access. The actual denied path is unknown; this change mitigates a known cross-workspace evidence-read hazard but **does not prove #97's precise cause or fix**.

**No-model operator preflight, after this PR is merged to main:**

1. In repository GitHub Actions, run **EF02 Antigravity headless access preflight (no model)** on the trusted `main` branch. It uses the same self-hosted runner label and checks the actual process account, `agy --help` support for `--print` and `--add-dir`, and whether user settings contain explicit `read_file` `ask` or `deny` rules. It deliberately never calls a model or prints settings secrets. Expected marker: `AGY_PREFLIGHT_PASS_NO_MODEL`.
2. Review the logged `RUNNER_ACCOUNT`, settings-present and Ask/Deny booleans. Config path for that same account: `~/.gemini/antigravity-cli/settings.json`. Do not edit another Windows user's profile or enable the old AI Commerce service.
3. Antigravity evaluates **Deny > Ask > Allow**. If an explicit ask/deny rule covers a requested file, an added allow cannot override it. First identify the exact denied path and resolve the narrow conflicting rule. Only if a needed file is genuinely outside the worktree/evidence directory and its path is independently verified, the logged-in runner owner may consider an exact `read_file(<verified directory>)` entry in `permissions.allow`, preserving existing settings and making a local backup. Never use blanket `read_file(*)`, `command(*)`, `write_file(*)`, `--dangerously-skip-permissions`, or mutate other runners.
4. Any real `agy -p` proof invocation may consume model quota. It requires a separately authorized, uniquely identified test attempt, inspected output, **no denied_actions**, and actual expected read evidence; a no-model preflight alone cannot prove tool authorization. Do not replay #97's claimed attempt. EF01 still returns `HEADLESS_TOOL_PERMISSION_DENIED` if permission is refused, regardless of AGY process exit 0.

**Testing and publication:** `tests/test_ef01.py` now asserts the two scoped workspace roots, disallows unprepared evidence paths, and exercises the same-action adapter handoff without a real model. Preserve source/test evidence and keep the existing candidate publication, provider quota and no-main-merge rules. A PR merge is distinct from a Windows preflight success and from a live headless read_file proof.

Reference: [Antigravity headless documentation](https://antigravity.google/docs/cli/headless/) and [CLI permissions](https://antigravity.google/docs/cli/permissions/).
