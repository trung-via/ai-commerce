# AI Commerce — Living project state


> **Chronological archive notice (2026-11-03).** This file's dated status sections cover earlier Roadmap and runner milestones; statements such as "not yet implemented" apply only to those timestamps. Do not treat them as current main status. After [PR #300](https://github.com/trung-via/ai-commerce/pull/300), active GitHub Actions and independent merge evidence are **Windows-only**; live HostOps/EF02/12-worker evidence still requires the Windows self-host. See the current PRs/Actions for the latest product and engineering disposition.


Updated: 2026-12-23 (ICT). Repository: `trung-via/ai-commerce`. Source baseline: `main@2af6840754bad014b67714a045a2e079fd9cacf9`.

## Current evidence and disposition — December 23, 2026

| Lane | Evidence boundary | Current disposition |
|---|---|---|
| Engineering / WakeHub | Protected Windows source CI (Windows-only since [#300](https://github.com/trung-via/ai-commerce/pull/300)); EF01/EF02 live engineering and scoped native Supervisor evidence are separately tracked. Compact V2 and exact dedup repairs merged ([#2712](https://github.com/trung-via/ai-commerce/pull/2712), [#2717](https://github.com/trung-via/ai-commerce/pull/2717), [#2728](https://github.com/trung-via/ai-commerce/pull/2728)); incumbent Supervisor health [#2730](https://github.com/trung-via/ai-commerce/issues/2730#issuecomment-7979879299), not a Send receipt. | Source/operation evidence for its specific scope only, not blanket native PASS. |
| REAL-01 M00 / A10 | Original M00 `SEND_RESERVED/UNKNOWN`; owner-assumption M05 intake contains no authenticated research evidence. | No replay; no market research or complete REAL-01 E2E PASS. |
| REAL-01 A03 native (A1) | Original row 1040 cleared; row 1129 PRE_SEND with original custody loss evidenced in [#2724](https://github.com/trung-via/ai-commerce/issues/2724#issuecomment-7978661426). Pending configuration retirement/upgrade #2743 succeeded; #2744 publication returned `PROJECT_ISSUE_CONFIG_PUBLICATION_UNVERIFIED`. Human hard circuit breaker [#2709](https://github.com/trung-via/ai-commerce/issues/2709#issuecomment-7985586742) triggered; [terminal reconciliation](https://github.com/trung-via/ai-commerce/issues/2709#issuecomment-7986663333) of already-started #2747 recorded only `PROJECT_A03_BRAIN_SCOPE_CONFIGURED`, `wake_sent=false`, `exact_chat_verified=false`. | `HOLD_BY_CIRCUIT_BREAKER` settles WS-1, not A1 native PASS. No new recovery, Send, reply, repair PR, Chrome restart/rebind, config reversal, or replay of possible effects. |
| REAL-01 direct fallback (A2) | [Actual owner-local receipt](https://github.com/trung-via/ai-commerce/issues/2709#issuecomment-7986812919), source c895bdd0, original committed intake; pure R2 SELECTED and R3 readback, 4 scenes/24 seconds. Receipt SHA-256 `9290960c4cab17fad121e89d5830b1862690125e66c5f533c8c658fac9ba2e82`. | `OWNER_DIRECT_IMPORT` / `OWNER_ASSUMPTION` semantic validation PASS only. Factual status UNVERIFIED; separate direct files, not native sidecars. No `BRAIN_WITNESSED`, live M00, production journal write or A04 readiness claim from A2. |
| A04 Brain aggregate consumer (WS-2) | [#2748 exact source review](https://github.com/trung-via/ai-commerce/pull/2748#issuecomment-7988961553), head 5d51ae6b, merged baseline 2af68407. [Windows CI 51301386919](https://github.com/trung-via/ai-commerce/actions/runs/51301386919): affected closure 65 test files, 28 groups; 7,419 PASS/4 expected SKIP/0 FAIL or ERROR; 2,164 subtests; Node 19/19 PASS. | `A04_BRAIN_AGGREGATE_READINESS_VERIFIED` on valid witnessed test fixtures; source accepted. Current REAL-01 native A04 readiness is NOT established. |
| A05/A06/A07/A08/A09/A11 | Historical A06/E01 local still-image FFmpeg render and A07 offline capability registry, A08 assisted distribution package accepted within offline scope; see October evidence below and [README](../../README.md). | December work does not demonstrate new generated media, provider capability/permission, public posting, live audience or settled commerce. No A04 executor, media, PULSE or publish invocation by WS-1/WS-2. |
| Legacy HostOps Training | [#2746 archive directive](https://github.com/trung-via/ai-commerce/issues/2746#issuecomment-7986719499). | `STOP_HOSTOPS_TRAINING_CEREMONY` / `ARCHIVED_REFERENCE`: Training OFF, 0/2 actual grade receipts, historical keys/pins/records intact, no enrollment/Start/signatures. |
| Foundation-First Track A | [#2746 TF01/TF02 checkpoint](https://github.com/trung-via/ai-commerce/issues/2746#issuecomment-7987170406), [Human model update](https://github.com/trung-via/ai-commerce/issues/2746#issuecomment-7987223643). Inspect AI 0.3.298, Promptfoo 0.128.0, DSPy 3.5.1 isolated feasibility. Two Codex smoke calls; derived transport-only verified roundtrip WITH_WARNING, backend identity UNKNOWN, original HOLD receipts retained. TF02 15 frozen synthetic cases (5 dev/10 held, separate oracles), no real TF02 call. | Human selects Gemini 4 Neon High for future calls; isolated same-account authentication preflight timeout, no Gemini model call. TF02 benchmark NOT RUN/NOT VERIFIED; no mixed-provider result, score or promotion. |

### What WS-2 actually changes

`accept_a03_brain_production_package` independently validates five canonical immutable sidecars, exact request/observation/reservation/selection/R2/R3 lineage and the original response bytes using R2-before-R3 parsing. It returns `A04BrainAggregateHandoffReceipt.v1` with `BRAIN_WITNESSED` and `SOURCE_HANDOFF_VERIFIED` only for exact protected witness inputs; model/effort UNKNOWN, skill proof UNVERIFIED. Inspection writes nothing; explicit receipt destination is optional and immutable. A03 readiness record states `a04_invoked=false`, media execution NOT_ATTEMPTED; factual/QA UNVERIFIED, rights UNKNOWN. Direct-import/mock/fabricated CLI provenance and premature generation/rights/QA claims are rejected. Legacy strict CLI consumer unchanged. See [source](../../src/ai_commerce/media/generation.py) and [read-only inspection](../../src/ai_commerce/production_orchestration/a03_brain_acceptance.py).

### Next bounded work

- [#2741](https://github.com/trung-via/ai-commerce/issues/2741): WS-2 merged; WS-3 documentation/hygiene then WS-4 simplification/80:20 product-core focus. No claim that the queued workflow retirement, archive or refactoring has completed. Preserve active custody/WRITE records; never erase history to simplify.
- [#2746](https://github.com/trung-via/ai-commerce/issues/2746): Track A only in isolated research environment; TF02 paired real benchmark only after authorized exact-profile access is observed. Track B code/de-bloat remains sequenced behind the product/source work; no new runtime Training ceremony.
- Product next work favors source-bound A03 to A04 to A05/A06 then A08/A09 evidence, under the Human-approved scope and individual effect boundaries. Do not infer live media/publishing access from source CI, a direct parser result, a configuration receipt, or an archived offline milestone.
- No A1 continuation or M00 replay is authorized by this documentation.

## Historical evidence archive — October 28–29, 2026

The dated historical record below is retained for provenance (not current operation or incomplete-work inventory). Earlier Ubuntu results predate the Windows-only policy; no current Ubuntu gate is implied.

## Source of truth

- Human-approved Governance v0.3: `CONSTITUTION.md`, `PROJECT_CONTRACT.md`, `docs/governance/HUMAN_ADOPTION_2026-10-27.md`.
- Canonical planning: `docs/roadmap/ROADMAP_A_CREATIVE_FIRST_V1_0.json` and `docs/roadmap/WORK_TREE_V1_1.json`.
- Research reference: Blueprint v1.2; research is not runtime proof.
- A01 implementation is the first *application skeleton*, not activation of EF01/EF02 or product capabilities.

## A01 scope

A01 corresponds to G01/G02/G03/G06/G08: packaging, importable CLI, architecture owners, targeted tests, project isolation.

## Implementation truth

- `A01`: source implemented; **Linux 12/12 targeted tests and Windows PowerShell 12/12 tests observed in Human-supplied screenshot**; see `A01_IMPLEMENTATION_REPORT.md` for verification boundaries.
- `A02`: **BUILD_VERIFIED_FOR_SCOPE (Linux local)** — 5 portable JSON Schema contracts, source/artifact SHA-256, mock provider, typed capabilities, CLI validation and example mock artifact. 41/41 project targeted tests after cross-platform date-time fix; an earlier Windows run showed 30 PASS / 1 FAIL on old code; **the corrected build subsequently showed 41/41 PASS on Windows in a Human-provided screenshot**. Evidence: `A02_IMPLEMENTATION_REPORT.md`.
- `EF01`: **BUILD_VERIFIED_FOR_SCOPE** — 12/12 local synthetic adapter tests and TWO Windows live executor attempts returned `BUILD_VERIFIED_FOR_SCOPE` with `EF01_EXIT=0` in Human-supplied screenshots: Codex `codex-002` (`gpt-6.1-sol/max`), Antigravity `agy-002` (`gemini-3.8-flash/medium`) on source `40558e0ea2392ef306d75af045d5844051c59ef8`. Full local logs and detailed diff not independently read.
- `EF02`: **M0-R ACCEPTED_WITH_DEFERRED_RISKS** (current disposition, 2026-10-28) — 5/5 live DAG, Windows parallel subprocesses, actual EF02→EF01→Codex process interruption + immutable checkpoints; real Windows runner-service outage and rare live negative paths intentionally UNKNOWN/deferred. WorkItem `EF02-MULTI-ACTION-001.json` is authoritative for evidence.
- `A03/A04`: scoped offline candidate from EF02 Issue #53, run #40735271832, 3/3 CANDIDATE_READY. Original integration sub-session had 16 pre-existing Git/PowerShell startup failures; the subsequent EF01 registered `project-tests` on the candidate recorded 365 passed, exit 0. Promotion to main is tracked independently. See the latest product disposition below.
- A05 rendering, model media generation, platform posting, analytics, settlement and M1: NOT_IMPLEMENTED / NOT_VERIFIED by this candidate.

## Unknowns and next steps

- A01 Python foundation installation and targeted tests on Windows: **PASS reported with screenshot evidence (2026-10-28)**. Exact `git rev-parse HEAD` of this workstation and interpreter `python --version` were not shown.
- Executor CLI invocation and selected model eligibility for **Codex gpt-6.1-sol/max** and **Antigravity gemini-3.8-flash/medium**: observed SUCCESS on Windows. The earlier `gpt-6.1` and `gemini-4-argon` attempts failed due to unsupported model and per-model quota respectively; installed CLI versions, billing and quota balances remain UNKNOWN.
- Windows runner registration and live EF02 execution observed (run 40657572754 and subsequent 5/5 DAG); **delivery to the original ChatGPT conversation remains UNKNOWN/not implemented**. Real Windows runner-service outage/recovery remains UNKNOWN/deferred.
- Product/media third-party accounts and publishing permissions: UNKNOWN.
- A02 Windows report (2026-10-28): prior revision 30 PASS, 1 FAIL in `test_digest_and_time_format_are_checked`, mock generation succeeded; date-time validator corrected and 41/41 local tests PASS; Windows post-fix retest now PASS per Human-provided screenshot: 41 passed in 2.08s. Exact Windows checkout commit SHA was not shown.
- Next product milestone: **A03/A04 Creative Factory**; optional EF01 Verify–Repair, EF02-D exact-chat wake and Direct Git/pytest performance backlog may proceed in parallel but are NOT gates. M0-R accepted with explicit deferred risks.

No git push, external post, media generation, commercial account linkage or paid API call is implied by any A01 test.

## EF01 implementation update — 2026-10-28

The EF01 standalone CLI and adapters have 12/12 local synthetic targeted tests PASS. Subsequently, Windows live conformance returned `BUILD_VERIFIED_FOR_SCOPE` for `codex-002` (Codex `gpt-6.1-sol`, `max`) and `agy-002` (Antigravity `gemini-3.8-flash`, `medium`), each with `error_code=null`, `EF01_EXIT=0`, source SHA `40558e0ea2392ef306d75af045d5844051c59ef8`, per Human PowerShell screenshots. Earlier `codex-001` (model not supported) and `agy-001` (quota exhausted) failures are retained. M0 core is evidenced for this scope; M0-R / EF02 remains OPEN. Full local attempt JSON/logs/changed-file hashes and exact CLI versions were not independently read. See `EF01_IMPLEMENTATION_REPORT.md`.


## EF01 full Windows regression — 2026-10-28

Human-provided PowerShell screenshot shows successful `git pull --ff-only origin main`, fast-forward `95228f2..ac970fe`, followed by `python -m pytest tests -q`: **53 passed in 5.89s, 0 failed**. Four earlier `WinError 193` failures from POSIX-style mock CLI shebang execution were corrected in `tests/test_ef01.py` by a Windows `.cmd` launcher (commit `ac970feff4914467c9279406003f6582bd2160d5`). Both Codex and Antigravity live attempts had already returned `BUILD_VERIFIED_FOR_SCOPE`. EF01 is complete **for the agreed local dual-executor engineering scope**; EF02 remote wake / M0-R remains NOT_IMPLEMENTED. This is screenshot-supported evidence, not an independently collected pytest log or a GitHub Actions run.


## EF02 Multi-Action implementation approval — 2026-10-28

Human approved update-for-implementation: Human/Brain may submit multiple concurrent engineering actions; EF02 must genuinely run ≥2 independent EF01 subprocesses simultaneously on Windows (initial configurable pool=2), with DAG scheduling, claim/dedup, per-action worktrees and Git candidate refs, plus aggregate GitHub feedback. Submission concurrency and process parallelism are separate claims; single-runner cross-batch jobs may queue. WorkItem `EF02-MULTI-ACTION-001` is ACCEPTED_FOR_WORK; **no EF02 runtime, GitHub Actions workflow or Windows runner has been activated by this planning commit**, and M0-R remains OPEN. Canonical source: `docs/governance/HUMAN_DECISION_2026-10-28_EF02_MULTI_ACTION.md`, `docs/engineering/EF02_MULTI_ACTION_IMPLEMENTATION_PLAN_V1_0_2026-10-28.md`, `contracts/RemoteActionBatch.v1.schema.json`.


## EF02 source implementation — 2026-10-28 (historic early snapshot)

GitHub-hosted test run 40648371883 passed on Windows and Ubuntu, including real overlapping Python test subprocesses and fake GitHub API claim races. This proves only source-level plumbing, NOT a remote Codex or Antigravity execution on the user Windows laptop. Remote Windows runner and M0-R remain OPEN. See docs/engineering/EF02_IMPLEMENTATION_REPORT.md.

## 2026-10-28 — M0-R accepted and optional EF enhancements planned (latest disposition)

`main` accepted [PR #50](https://github.com/trung-via/ai-commerce/pull/50) with M0-R `ACCEPTED_WITH_DEFERRED_RISKS`; [Issue #10](https://github.com/trung-via/ai-commerce/issues/10) was closed only for the accepted scope. Evidence includes DAG run 40665011616 and real scoped EF02→EF01→Codex interruption run 40715394122. Runner SERVICE loss/recovery and other live rare negatives remain `UNKNOWN_DEFERRED_UNTIL_REAL_INCIDENT`; no blind replay. Some earlier chronological sections above describe pre-implementation snapshots and must NOT supersede this latest disposition.

Human approved three **planned, not implemented** optional extensions: [EF01-R](../../work_items/EF01-VERIFY-REPAIR-002.json) (P1, bounded verify→repair loop in one EF02 action); [EF02-D](../../work_items/EF02-EXACT-CHAT-WAKE-002.json) (P1, verified exact-chat wake with GitHub fallback); [EF01-P](../../work_items/EF01-DIRECT-GIT-PYTEST-003.json) (P2, optional Git executable + measured pytest-xdist up to 12 workers). Full decision: [EF enhancements](../governance/HUMAN_DECISION_2026-10-28_EF_ENHANCEMENTS.md). No provider invoked, chat wake delivered, 12 workers executed, new runner installed, or changes to original EF01/EF02 runtime by this planning record. Creative Factory A03/A04 remains the next product-facing lane and is not gated by any of these enhancements.

## 2026-10-29 — A03/A04 dependency integration, EF02 review and promotion

The supplied dependency-composed checkout at `c92575c951045f19edb397fe339f4686fa6784da` contains both A03/A04 implementations. All 20 parent-owned files are preserved. Shared CLI commands now save/inspect/reframe pinned concepts and run local import/mock asset jobs. An immutable handoff associates the exact selection with A04's unchanged manifest; reopening verifies saved creative identity, manifest binding and actual asset bytes.

This was created as a **scoped candidate**. Codex's internal focused A01/A02/A03/A04 + integration regression: **242 passed, 2 skipped**, exit 0, 91.77 s. Its internal full registered `project-tests` (`python -m pytest tests -q`): **347 passed, 16 failed, 2 skipped**, exit 1, 114.04 s. The failing IDs match the composed pre-edit baseline (**317 passed, 16 failed, 2 skipped**): 15 Git DLL startup failures and one PowerShell `WinError 1920`. The two A04 native symlink/junction checks were skipped in that sub-session. All **30 new integration cases passed** there. **Subsequent EF01 registered verification on the candidate recorded 365 passed, exit 0, 78.73 s**, in [EF02 run #40735271832](https://github.com/trung-via/ai-commerce/actions/runs/40735271832), with no automatic inference that the prior environment startup problems were repaired. Promotion to main is separately tracked by GitHub PR.

No parent modules, EF01/EF02 implementation, governance, Roadmap, schemas, packaging or sibling work items were changed. A03 concepts remain explicitly TEST_ONLY_MOCK with unverified assertions; A04 uses local imports or an explicitly synthetic PNG fixture. No network/model credentials, external media generation, publishing or creative-quality acceptance is claimed. **A05, MP4 rendering and M1 remain incomplete.** Existing EF dispositions above are not advanced by these product tests.

Exact commands, environment overrides, source identities, evidence hashes and unresolved verification failures: [A03/A04 integration report](A03_A04_INTEGRATION_REPORT.md).

### Post-executor EF01 evidence — 2026-10-29

EF02 Issue [#53](https://github.com/trung-via/ai-commerce/issues/53), workflow run [40735271832](https://github.com/trung-via/ai-commerce/actions/runs/40735271832), resulted in 3/3 scoped candidate-ready actions (A03, A04 and fan-in Integration), all Codex `gpt-6.1-sol/max`. The integration candidate SHA `22adb25000fedb640c9525ed92ca9d6ae1d19215` passed the EF01 registered `python -m pytest tests -q` with **365 passed, 0 failed, exit 0**. Original Codex sub-session failure logs remain historic, distinct evidence. A03/A04 remain offline mock/import only, not real AI generation or A05; no account permission or expenditure is implied. Main branch status must be checked independently from this evidence record.

## 2026-10-29 — A07 v1 D01 verified and merged (offline only)

[PR #75](https://github.com/trung-via/ai-commerce/pull/75) merged Channel Capability Registry v1 to `main@0e57caf9d23b0aae01627490a42f3de2068f95c8`. A07 has a provider-neutral, evidence-aware offline registry with exact account/app/market/surface/action matching, append-only SQLite snapshots, JSON contracts, deterministic evaluator, CLI and metadata profiles for TikTok, Facebook, Instagram and YouTube. [A07 CI #40824806875](https://github.com/trung-via/ai-commerce/actions/runs/40824806875): **65 passed Windows; 65 passed Ubuntu**. [A06 regression #40824806922](https://github.com/trung-via/ai-commerce/actions/runs/40824806922): **897 passed Windows; 896 passed, 1 skipped Ubuntu**. This closes **A07/D01 offline scope only**. A recorded `ALLOW` is not a live provider entitlement; there is no social OAuth, token, app audit, upload, public post, publication receipt or affiliate placement proof. **A08/D02-D04 remains PLANNED; M2 is not achieved.** See [WorkItem](../../work_items/A07-CHANNEL-CAPABILITY-001.json) and [report](../engineering/A07_IMPLEMENTATION_REPORT.md).

## 2026-10-29 — A08 D02/D03/D04 verified and merged (offline assisted M2 scope)

[PR #78](https://github.com/trung-via/ai-commerce/pull/78) merged A08 into `main@8d02bd15613220c06bcfb67225622674d70b3ffc`. It verifies an A06 MP4/provenance delivery before exporting immutable distribution package video/text/hash, supports manual posting handoff, and records append-only user-supplied publication evidence with explicit SUBMITTED vs PUBLISHED_CONFIRMED vs PUBLIC distinction. [A08 CI #40831199268](https://github.com/trung-via/ai-commerce/actions/runs/40831199268): **60 passed Windows; 60 passed Ubuntu**. [A07 CI #40831199192](https://github.com/trung-via/ai-commerce/actions/runs/40831199192): **65 passed Windows; 65 passed Ubuntu**. [A06 full regression #40831199309](https://github.com/trung-via/ai-commerce/actions/runs/40831199309): **907 passed Windows; 906 passed, 1 skipped Ubuntu**. **A08/D02-D04 and M2 are accepted strictly for OFFLINE_ASSISTED_SCOPE.** The system has not logged into any social provider, submitted any real media, or live-verified any receipt or public visibility. All user-provided receipts remain `USER_SUPPLIED_NOT_LIVE_VERIFIED`. A09 and D05-D08 remain planned; no live distribution or audience results are implied. See [A08 WorkItem](../../work_items/A08-ASSISTED-DISTRIBUTION-001.json) and [implementation report](../engineering/A08_IMPLEMENTATION_REPORT.md).
