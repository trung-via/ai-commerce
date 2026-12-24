# One Brain S2: A10 local direct research transfer

S2 is a local transfer-and-consumer path only. It does not dispatch a model,
Wake, browser, A04, media, publication or training operation. It never resumes
the historical REAL-01 M00 (the direct mode explicitly rejects that job).

## Trusted owner caller contract

The trusted local caller resolves the existing LocalAuthorization and its
independently observed source SHA and permitted effects. No authorization,
direct origin choice, or local file path is taken from model output or research
input. Use the same existing production and A10 state roots and one new
journey/job/cycle. The direct-mode option is a Python owner-call parameter, not
a model payload field or a CLI grant-maker.

1. Call the existing opportunity.bridge.cli.run_automation(request, ...,
   mode="brain-research", direct_research=True, production=owner). It commits a
   registration and writes canonical research_request.json before returning
   WAIT/M00_RESEARCH_PENDING. The request digest includes the direct
   registration kind and the existing owner scope, and conflicts with any
   registration of the same job in native mode.
2. Read back the registered request and derive
   opportunity.core.models.direct_research_binding(request_sha256).
   This is a deterministic task binding, not a Wake reservation; for the
   existing A10ResearchResult.v1 wire shape put this value into the field
   historically named reservation_id. The accepted direct journal and receipt
   use direct_binding_sha256, not reservation_id or local_correlation.
3. Mark D performs bounded reasoning with actual research evidence under the
   approved MRI method. Preserve original source captures separately when
   available; normalized M00 captures are Brain-reported records, not original
   provider bytes. The trusted caller transfers actual exact result bytes
   into a local file and independently pins SHA-256. The transfer itself is not
   proof of a provider invocation, native chat message, or factual correctness.
4. Call owner.accept_a10_direct_research_result(request_sha256,
   response_path=trusted_transfer_file, response_sha256=observed_sha256).
   It verifies raw bytes and registered identity, reconstructs the receipt,
   commits exact raw/receipt files and a row to the existing production journal,
   then independently reopens the pair. Identical recovery is idempotent;
   conflict or tampering is rejected. Do not reconstruct or replace a missing
   original response by prompting the model again.
5. Call owner.continue_a10_research(request_sha256). This reuses the existing
   M01–M05 route and the same outbox into A03 intake. No-suitable and insufficient
   decisions retain their existing semantics and produce no A03 invocation.

A10DirectResearchReceipt.v1 explicitly states LOCAL_MARK_D_TRANSFER,
native_transport NOT_VERIFIED, factual_status UNVERIFIED, rights UNKNOWN and
model/effort UNKNOWN. No fabricated browser/CLI observation is accepted.
Default native discovery and A03 Wake discovery deliberately exclude every
direct registration even when accepted. A trusted owner can use exact-request
direct lookup, retaining its originally committed scope. For S3 the existing
owner.inspect_a03_brain_request is read-only; do not call the native A03 Wake or
construct a fabricated A03BrainDotObservation.

For a read-only direct journey index, use the existing inspect_journey with
direct_research=True and the exact authorization_ref, job_id, registration
digest and state roots (CLI adds only --direct-research). Default index and
Wake discovery remain native-only. It reports Direct/non-native provenance and
after verified M05 receipt reopens the normalized M00 manifest/captures with
relative paths, SHA-256 and source-reference digests. Those files are
Brain-reported evidence, not a provider-authenticated original or market PASS.
