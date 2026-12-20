# Training V2: protected Supervisor return-only pilot seam

The existing protected operational Supervisor tick can consume one process-local
Training return handoff. Unconfigured runs, dry-run, observe-only, pending upgrade,
paused Chrome and legacy/direct receivers cannot take this new readback path.
The launcher and public CLI do not construct this handoff. This change therefore
does not activate a native Training sender or enroll a grader.

The private host composition must supply a previously authenticated exact USER
turn, request bytes, round reservation, route generation, owned document, scope,
a signed independent receipt, and the actual two bounded artifact byte sequences
in frozen order. The existing CDP decoder observes, but does not create or
navigate to, the original training document. The receiver checks Chrome and
Supervisor custody and actual arm bytes before accepting the signed grade, and
rechecks custody after verification. Student receipt hints are not a grade.
Duplicate grade admission is rejected by the existing ledger.

The readback is bounded to three attempts, separated by ten seconds of
cooldown with an intervening ordinary Supervisor tick. All attempts must
start within two minutes of the first attempt. Retries are read-only for the same immutable handoff:
temporary CDP failures, an exact USER turn not currently mounted, and an
unfinished or nonfinal second read can wait. Conflicting completed answers,
changed identity/custody, a verified missing original document, and rejected
grades do not retry. Pause or a pending upgrade admits no read. Exhaustion
does not reopen a tab, resend the request, or activate Training.

One handoff accepts at most one grade and does not reserve or send a successor,
even on an improvement in an unpaused ledger. This leaves the accepted exact
receipt available for the existing authorized resume path. Training bytes,
account and document details do not appear in the Supervisor result.

Activation still requires a protected sender/admission path, real independent
grader enrollment, verifiable private artifact custody, and an exact native
one-round acceptance. Do not repurpose generic Wake, A10 or PULSE to supply
Training scope or replay ambiguous sends.

## Optional owner-authorized first send (source-only)

The installed launcher still supplies no Training send job or enrolled owner
policy. Do not pass this input through the Issue body, command line, ordinary
Wake/A10/PULSE configuration, or public runner. Missing either private input
leaves the regular tick unchanged.

A future protected owner composition must separately obtain (1) the private
frozen two-round plan, (2) the exact expiring owner approval, (3) the enrolled
owner public policy and separate grader public policy with pinned verifier,
(4) the owner-controlled Training ledger under the protected config parent,
and (5) an actual independent grader and artifact source for readback. The
approval uses the Training-only domain, binds source/launch/SID/account/route
and exact ordered manifests, and cannot come from a grader signature, a
learner, a generic Supervisor receipt or an arbitrary callback. Matching
public approval and grading keys are rejected but different keys alone do
not prove independent grading.

The first-send source constructs the fixed typed adapter, never changes the
read-only grade adapter, verifies the live owner and exact Chrome generation,
and admits at most one attempt through the same Supervisor tick mutex. The
existing ledger persists the manifest first; opening, staging, click and
exact USER witness are monotonic for the original owned tab. No auto-close,
retry, resume-on-restore, second tab, queue, new grant or production enablement
is provided by this source. A new approved native composition, ordinary
trusted Windows CI and real host verification are still required.

For the optional second round, the same running protected Supervisor opens
one private process-local completion slot only after the original exact USER
was observed. A protected private producer may supply one immutable result
(signed receipt and two ordered arm files) for that exact original round,
not a grade, target or callback inferred from the learner. The slot admits
no history, backlog, replacement, pre-USER result, or restart restoration;
no extra worker or polling clock is created. The ordinary tick reads it
without waiting for the producer. The consumer
reconstructs the original scope from the frozen plan and durable document and
USER witness, uses the same observe-only adapter on that exact document, and
validates the signed receipt and actual arm digests before invoking the
atomic accepted-grade resume. The fixed sender can then attempt only the
distinct second manifest in the same still-valid owner grant. Wrong or
missing data never falls back to an initial send. The installed launcher
still has no private producer or automatic grade handoff; these code paths
are inert without protected composition, not a live pilot.
