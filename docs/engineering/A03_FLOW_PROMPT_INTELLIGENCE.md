# FPI-20261226-01: direct A03 Flow companion, local A04 input readback

The existing A03 aggregate response, direct task, R2/R3 readbacks, production
package and read-only A04 readiness receipt remain closed and unchanged.
Only the trusted local owner explicitly selecting Flow work calls the new
service. No old journey is upgraded automatically. No added runtime stage,
Wake action, provider selection, queue, browser action or publication.

## Local service

1. Complete the existing direct local A03 R2/R3 transfer through
   `register_a03_direct_task` / `accept_a03_direct_result`.
2. Author the seven-field Flow-specific candidate JSON described by
   `creative/flow_plan.py` separately from the incumbent R3 wire.
   Bound every shot to a video target and the original scene timeline.
   Author separate reference image prompts and motion prompts, including
   intentional holds; preserve script segment IDs and exact native dialogue
   words (not mandatory punctuation). Claim neither verified rights nor
   native capability. Recipe/provenance text is an authored declaration,
   not proof of actual model invocation or adoption.
3. Invoke `production_orchestration.a03_flow.commit_a03_flow_plan(owner,
   a10_request_sha256, candidate_path=..., candidate_sha256=...,
   expected_parent_package_sha256=...)`. It reopens the actual committed
   selected R3 independently before storing an immutable canonical
   `A03FlowProductionPlan.v1` in the existing CreativeSidecarStore. The
   returned content digest is the explicit transfer to the local A04 owner.
   Revision 2+ supplies the preceding plan digest; unchanged payloads cannot
   create another revision. Old R3 bytes remain untouched.
4. `read_a03_flow_plan(..., plan_sha256=...)` verifies parent, exact bytes
   and revision history. For a non-generating fixture, use
   `inspect_a04_flow_inputs(..., plan_sha256=..., input_path=...,
   input_sha256=...)`. Its closed `A04FlowDryRunInputs.v1` envelope binds
   the selected companion, existing owner authorization reference, exact
   `FlowDryRunCapability.v1` fixture bytes and input assets. Each selected
   reference requires matching SHA-256 image bytes, media validation and
   matching local fixture authorization evidence, including declared
   dependencies. Capabilities distinguish mode/duration/aspect/ref-limit,
   effective project audio and model family. The returned immutable
   logical decisions contain exact authored/resolved prompt byte hashes,
   exact script segments and v2 GenerationJobRequest-shaped fixture
   requests with unknown rights. No native submitted prompt hash exists.
   For an explicit persisted local transfer, call `commit_a04_flow_dry_run`
   with the same owner and pinned input/plan arguments; it returns the exact
   immutable separate readback digest in CreativeSidecarStore.
   `read_a04_flow_dry_run` reopens it using `readback_sha256`, re-verifies
   current input bytes and the existing `GenerationJobRequest.from_dict`
   parser, checking exact resolved prompt/request/decision hashes. Same input
   produces identical custody; no job is submitted or new journal opened.

The fixture-only resolver cannot attest actual Flow capability, rights,
asset-generation or approved-frame-extraction lineage. An unresolved
reference, unsupported setting or absent local fixture authorization
cannot return input-ready. Conditional edit/extend plans are never
resolved into an effect by this service. The fixture provider name is
not an executable Flow provider. `INPUT_READY` is expressly scoped to
`LOCAL_DRY_RUN_FIXTURE_ONLY`. The existing
`A04DirectReadinessReceipt.v1` remains `a04_invoked=false`.

The incumbent V2 `GenerationJobRunner.submit` always reserves its submit
marker and calls its synthetic adapter; its only admissible backend creates
a simulated provider event. The incumbent V1 `LocalMediaRunner` dry-run
accepts `MediaRequest`, which cannot carry V2 prompt/mode/reference fields.
Neither can honestly represent an actual Flow dry-run adapter invocation.
The existing PULSE receiver takes a closed legacy directive/handoff packet
rather than this direct companion, and may render after journal admission.
For this increment the explicit receipt is an A04 local typed request
transfer/readback only; PULSE adapter/journal remains NOT_ATTEMPTED.

Native A04 input resolution and PULSE submission require independently
observed actual capability, asset provenance/rights and effect-specific
authorization in the existing owner. These are not exercised or granted
by fixture validation. Generated media, quality, credits and publication
remain unverified/not attempted.

The existing MT-01 component-onboarding mechanism maps the new companion,
local consumer and current negative/positive tests in flow-production-plan.json.
Existing pinned owner manifests and all test oracles are unchanged.
