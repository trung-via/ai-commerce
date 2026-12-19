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
