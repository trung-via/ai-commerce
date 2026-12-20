# Dormant owner-local Training handoff follow-up

This is a local source draft extending #2619. Existing Windows bootstrap still
does not call it. No installer, task, credentials, repository mutation, public
Issue/CLI command, or producer is added.

## Fixed data and explicit control

- The authorized interactive Supervisor resolves its existing private runtime
  config and the existing reserved Training ledger `training-v2.sqlite3` in
  that config's directory. Both control and feed use the current protected
  owner revalidation and exact two-manifest admission grant. A call that sets
  the Pause flag does not launch Chrome, enqueue work, or reopen a round.
- The producer puts its two **actual**, ordered compressed-or-plain opaque
  arm files in `training-v2-completion/<original-round-id>/`, beneath the same
  owner-private config directory, using fixed names `arm-a.bin` and
  `arm-b.bin`. The independent grader signs the **existing** grade receipt
  schema and the authorized compositor makes `grade.receipt.json` visible
  last after both file snapshots are complete. Write staging and atomic
  publication belong to that protected compositor, not this read-only adapter.
- The path is derived from the frozen original round's exact hex identity,
  never from a user argument, received grade content, GitHub, browser message,
  alternate lookup or directory scan. It is not another journal/queue. No
  local path, artifact content, raw verifier output, hidden label mapping, or
  grader oracle belongs in public outputs. Keep the oracle in the grader's
  independent custody; neither learner nor a producer staging directory
  contains it. Keep the signing key solely with its holder; enrollment pins
  the public signer policy, not a private key.
- No actual grade files are read without the original manifest, click fence,
  document and stable USER custody. The existing protected private path reader
  rejects reparse/link/foreign-owner paths, bounds bytes, checks receipt
  identity and exact arm order, and re-reads the same receipt and original
  ledger custody before handing its immutable payload back. The existing
  protected Supervisor must again observe the actual original Dot document and
  verify the full grade against the actual signed evidence before advancement.

## Before first real use

1. Complete #2619 Windows evidence and source review/merge, then review and
   authorize this new source slice and supported owner-local launch/control
   registration. Do not give generic Wake, A10, issue ingress, shell or stale
   Supervisor state Training privileges.
2. Verify the actual current owner Launch/Run, source SHA, private custody,
   account and enrolled independent public signer policy. A real independent
   grader/operator must nominate an actual public identity and an allowed
   local file-delivery mechanism; test fixtures cannot establish that fact.
   Freeze the two cases/rubric/arms, sign the exact current launch-specific
   owner grant, and do not copy keys or hidden grading oracle into Chat/GitHub.
3. An authorized owner composition may connect this adapter plus the already
   existing in-process completion slot under the same Supervisor tick.
   Use only one scoped ledger Start/Pause change at a time with known
   current authority and readback; unknown original attempts remain sealed.
4. Score and publish only the two exact named ordered learner files actually
   observed for the first USER/doc. Observe a private accepted grade, actual
   successor receipt and second grade before calling the native pilot
   complete. The adapter itself does none of these operations.

## Control custody and ambiguous results

- Start uses the scoped live owner check and verifies a still-fresh exact
  signed grant *inside* the zero-wait SQLite transaction at the CAS. The
  existing Windows no-delete, no-reparse final-file handle stays held across
  SQLite's pathname reopen and is checked against the same file at the
  boundary. Without native no-delete custody the real control is inert.
- A busy transaction reports no effect. An uncertain response after a CAS
  was attempted is `TRAINING_PRIVATE_CONTROL_UNKNOWN_READBACK`; use the
  independent same-file readback only. Do not replay or try a new key.
- Expiry of a Start grant does not automatically reverse a completed act or
  authorize another. A one-way safe Pause mirror uses only the already
  protected current runtime's owner-authored `chrome_lifecycle=paused` under
  exact same-generation verified Run/source/account custody. It cannot
  unpause, repair or enroll an absent runtime and is not a new control lane.
- Receipt absence is a no-follow read outcome. A symlink, reparse point,
  foreign owner, torn receipt, wrong signature/round/arm order, or changed
  exact original document/USER is not an empty result and cannot populate
  the completion slot.
- The fixture exercises both exact signed grades and verifies no third round.
  The local file pre-filter itself is not a grade validator and never admits
  a grade; actual CDP-derived witness + current ledger + registered grader
  still gate acceptance in the existing Supervisor grade verifier. Final
  round grading remains the existing grade-only observer.

### Unsigned assessor preflight

`prepare_unsigned_grade` is an offline, private, in-memory preparation step. It
requires the exact observed original response, frozen private scope, two actual
blind arm bytes in observed order, and a separate supplied assessor verdict.
It reuses the acceptance binding/checks and returns canonical unsigned body
bytes and the fixed intended filenames with sizes/digests, not raw artifacts,
a signed receipt, or a permission to publish. Keep the unsigned body and
private scope out of learner outputs. The preflight does not authenticate
producer custody, independently enroll an assessor, sign, write, or publish.
An authorized owner-local publisher and independently controlled signer are
still needed; the protected consumer will revalidate the signed receipt.

### Protected tick composition

An internal caller may supply one typed `_TrainingOwnerLocalComposition`
to the existing Supervisor. It takes an existing frozen job and the separately
pinned owner enrollment; the tick derives the exact Run identity from existing
protected custody and verifies the grant before use. It does not automatically
change the durable Pause state. Only after the original durable USER does the
ordinary tick read the fixed owner-local paths and stage one exact signed
result in the same in-process slot for the existing acceptance path. After a
proven successor USER, the preceding slot is erased and a new single-result
slot is armed for that exact successor. Its final grade is read-only as to
the browser and can never call the sender or reserve a third round. Absent
data yields normal work, unsafe data stops Training, and no new background
process is created. The installed launcher continues supplying no composition;
an authorized operator must provide a genuinely enrolled, exact-launch plan
and an independent owner-local publisher before a production integration.

### HT-PILOT-REAL-01: pinned V2 arm bytes and objective preparation

This is signed-grade **preparation**, not publication or activation. A
protected Training plan may explicitly set `TrainingDotReturn.outcome_version=2`.
It then uses `TrainingDotRequest.v2` in the exact reserved ASCII prompt and
`TrainingDotOutcome.v2` in the exact original final assistant response. The
manifest binds the outcome mode through the exact prompt digest. The response
contains exactly two ordered `{artifact_ref, payload}` items. Each payload is a
JSON string containing the original structured arm JSON; the observed decoded
string's exact UTF-8 bytes, including any interior whitespace, are retained.
The host derives the arm digests. The total V2 response is bounded at 16 KiB
and each arm at 4 KiB. V1 remains digest-only; it cannot feed objective grading.

`prepare_witnessed_objective_grade` requires the existing process-local
verified Doorbell witness, frozen case and rubric digests and an independently
held oracle. Learners see case facts and admissible answer categories, not
the oracle. The deterministic scorer uses the two exact observed answers (the older
caller-supplied score API accepts V1 only) and returns an unsigned body and the two exact artifact bytes in memory. Do not
publish those bytes or substitute fixture keys for the grader. Invalid or
mismatched results produce no unsigned candidate from this route. No score
or evidence claimed by the learner is trusted as a grade.

The installed launcher remains unchanged. Before attempting a real pilot,
the existing protected tick must be able to observe the original final
assistant **before** waiting for its signed completion receipt. A registered
independent native signer and owner-local receipt-last publisher must then
receive the pinned evidence under the current grant. An already-unpaused
ledger is not a current Run's Start; require the exact fresh authenticated
Start/readback. Do not infer this from a GitHub Issue, an old Run or CI. No
extra worker, queue or public ingress. Never re-send on unknown delivery.
Two real rounds would verify transport and grading, not improvement in model
quality.
