"""Use only from the separate, source-pinned interactive Training bootstrap.

The Human keeps the signing key. This command emits canonical bytes for
personal signing, or verifies the fixed detached signature and stages one
exact START. Neither branch starts Training or calls a provider.
"""
import base64
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from secrets import token_hex
import time

from ai_commerce.hostops_v3.contract import canonical, decode
from ai_commerce.learning.training_admission import (TrainingLaunchBinding, TrainingOwnerEnrollment, ISOLATED_ACCOUNT, OWNER_LOCAL_TRUE_FLAT)
from ai_commerce.learning.training_grade import TrainingGradeAuthority
from ai_commerce.learning.training_operator_exchange import (hold_directional_slot, provision_fixed_pilot_directories, hold_operator_slot, _LOCAL_DIRECTORY)
from ai_commerce.learning.training_operator_native import installed_local_grader_sid, hold_grader_process
from ai_commerce.learning.training_operator_protocol import (
    OperatorChallenge, GraderProcess, challenge_body, check, ready_body, start_body, verify_operator_start,
    _READY, _verify,
)
from ai_commerce.learning.training_owner_local import (
    _HANDOFF, _RECEIPT, _owned_bytes, initialize_owner_training_paused, load_owner_training_inputs, prepare_owner_training_proposal,
    read_owner_training_started, set_owner_training_paused,
)
from ai_commerce.learning.training_verifier_custody import _windows_system_directory, windows_training_verifier_custody
from ai_commerce.wakehub_runtime import runner

_MAX = 24576


@contextmanager
def _current_attended_owner(bootstrap):
    from ai_commerce.hostops_v3 import personal
    from ai_commerce.hostops_v3.security import windows_identity
    from ai_commerce.remote import chrome_acquisition

    check(os.name == "nt" and sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
          and type(bootstrap) is dict and set(bootstrap) == {"source_sha", "source_digest"})
    raw = runner._supervisor_deployment_value("Run")
    run = personal._parse_supervisor_intent(raw, require_instance=True)
    check(run is not None and bootstrap == {k: run[k] for k in bootstrap})
    owner, _ = runner._supervisor_owner_session(project_run=run)
    path = owner[0] / "AI-Commerce" / runner._RUNTIME_CONFIG_LOCATIONS[0]
    check(path == Path(run["config"]) and personal.ROOTS["workspace"] == runner._CODE_ROOT)
    check(personal._git("rev-parse", "HEAD").strip() == run["source_sha"]
          and personal._git("config", "--get", "remote.origin.url").strip() in personal.TRUSTED_ORIGIN_URLS
          and not personal._git("status", "--porcelain=v1", "--untracked-files=all", "--", "src").strip())
    src = runner._CODE_ROOT / "src"
    entries = personal._git("ls-files", "-v", "-z", "--", "src").rstrip("\x00").split("\x00")
    check(0 < len(entries) <= 4096 and all(e.startswith("H src/") for e in entries))
    sources = tuple((src / "ai_commerce").rglob("*.py"))
    inventory = {e[2:] for e in entries if e.startswith("H src/ai_commerce/") and e.endswith(".py")}
    check({p.relative_to(runner._CODE_ROOT).as_posix() for p in sources} == inventory
          and all(chrome_acquisition._no_links(p) for p in sources))
    manifest = sorted([p.relative_to(src).as_posix(), sha256(p.read_bytes()).hexdigest()] for p in sources)
    check(sha256(json.dumps(manifest, separators=(",", ":")).encode("ascii")).hexdigest() == run["source_digest"])
    if run.get("project_issue_config") is not None:
        runner._project_issue_run_config_pin(path, runner._CODE_ROOT, owner, run)
    else:
        check(runner._deployment_config(path, runner._CODE_ROOT, owner)[0] == run["config_digest"])
    runtime = runner._read_runtime_config(path, runner._CODE_ROOT)
    check(runtime.registration.project_only and runtime.principal == owner[2] and runtime.project is not None)
    launch = TrainingLaunchBinding(run["source_sha"], run["instance"], owner[2], runtime.project.account_id,
                                   runtime.registration.binding.generation,
                                   runner.cdp_doorbell._OWNER_DOT_URL_SHA256)

    def guard():
        check(chrome_acquisition._enrollment_operator(attended=True) == owner
              and windows_identity() == (owner[2], False)
              and runner._supervised_desktop(owner[1], owner[2]) == run["desktop"]
              and runner._supervisor_deployment_value("Run") == raw
              and runner._supervisor_active()
              and runner._supervisor_deployment_value("StartPending") is None
              and runner._supervisor_deployment_value("UpgradePending") is None)
        runner._revalidate_owned(runner._snapshots((runtime.path, runtime.raw)),
                                 runner._CODE_ROOT, runtime.path, owner[2])

    guard()
    health = personal._read_supervisor_health(
        runner, {k:run[k] for k in ("source_sha","source_digest","config_digest","desktop","session","nonce")},
        Path(sys._base_executable).with_name("pythonw.exe"), owner, require_fresh=True)
    check(health is not None and health.get("mode") == runner._OPERATIONAL_TICK_V1)
    run_sha = sha256(raw.encode("utf-8")).hexdigest()
    if runtime.project.account_id is None:
        from ai_commerce.learning.training_identity import TrainingOwnerRoomIdentity
        policy = runner._read_a03_brain_standing_policy(runtime)
        check(policy is not None and policy.owner_room is not None)
        anchor = policy.owner_room
        chrome = runner._compose_supervisor_chrome(runtime, lambda: False, project_local=owner[0])
        sender = chrome.sender
        sender.project_context = (owner, run["desktop"])
        initial = chrome._lifecycle_snapshot()
        state, browser = sender._owner_snapshot()
        check(initial[0] == state == "OWNED" and not initial[2]
              and sender._matches_owner(initial, owner, run["desktop"]))
        _, created = runner._owned_chrome_process(browser[4], browser[5])
        generation = runner._check_project_browser_generation(browser, created)

        def browser_guard():
            guard()
            check(runner._read_a03_brain_standing_policy(runtime) == policy)
            current_state, current_browser = sender._owner_snapshot()
            check(current_state == "OWNED" and runner._same_project_browser(browser, current_browser)
                  and sender._same_lifecycle(initial, chrome._lifecycle_snapshot()))
            runner._check_project_browser_generation(current_browser, created, native_created=generation)

        observed, code = sender.adapter.observe_open_dot_owner_room_commitment(
            binding=runtime.registration.binding, owner_user_ref=anchor.owner_user_ref,
            owner_body_sha256=anchor.owner_body_sha256, native_run_sha256=run_sha,
            source_sha=run["source_sha"], revalidate=browser_guard,
        )
        check(code == "OWNER_ROOM_WITNESSED" and observed is not None
              and anchor.matches(observed, native_run_sha256=run_sha, source_sha=run["source_sha"],
                                 document_sha256=observed.document_sha256))
        browser_guard()
        launch = replace(launch, owner_room=TrainingOwnerRoomIdentity(run_sha, anchor.commitment))
        yield runtime, launch, owner[1], run_sha, browser_guard
        browser_guard()
        return
    yield runtime, launch, owner[1], sha256(raw.encode("utf-8")).hexdigest(), guard
    guard()


def _scope_from_pinned_bytes(data, launch, run_sha, now, trust_mode=ISOLATED_ACCOUNT):
    values = decode(data, _MAX)
    scope = OperatorChallenge(launch, run_sha, values["plan_sha256"], values["paused_sha256"],
                              tuple(values["manifests"]), values["grant_sha256"], values["grader_sid"],
                              values["nonce"], values["issued_at"], values["expires_at"], trust_mode)
    check(data == canonical(challenge_body(scope, now)))
    return scope


def _grader_sid(launch, trust_mode):
    if trust_mode == OWNER_LOCAL_TRUE_FLAT:
        check(launch.owner_room is not None)
        return launch.windows_sid
    check(trust_mode == ISOLATED_ACCOUNT)
    return installed_local_grader_sid(require_standard=True)


def _owner_slot(config, trust_mode, **kwargs):
    if trust_mode == ISOLATED_ACCOUNT:
        return hold_directional_slot(**kwargs)
    return hold_operator_slot(trust_mode=trust_mode, config=config,
        repository_root=runner._CODE_ROOT, role="owner", **kwargs)


def _stage_owner_room_challenge(launch, loaded, *, now, revalidate, prepare_paused,
                                enrollment_material=None, config=None, trust_mode=ISOLATED_ACCOUNT):
    """One fixed pilot: exact signed grant first, immutable challenge last."""
    check(launch.owner_room is not None)
    room, grader_sid = launch.owner_room, _grader_sid(launch, trust_mode)
    args = dict(run_sha256=room.native_run_sha256, owner_sid=launch.windows_sid,
                grader_sid=grader_sid, revalidate=revalidate)
    with ExitStack() as held:
        def slot(direction, name):
            return held.enter_context(_owner_slot(config, trust_mode, direction=direction, slot=name, **args))
        grant_slot, challenge_slot = slot("owner", "admission"), slot("owner", "challenge")
        enrollment_slot = slot("owner", "enrollment") if enrollment_material is not None else None
        future = (grant_slot, challenge_slot, slot("owner", "start"), slot("grader", "ready"),
                  slot("owner", "request-1"), slot("owner", "request-2"),
                  slot("grader", "response-1"), slot("grader", "response-2"))
        if enrollment_slot is not None:
            future += (enrollment_slot,)
        for channel in future:
            with channel.read(131072) as earlier:
                check(earlier is None)
        enrollment = None
        if enrollment_slot is not None:
            enrollment = enrollment_material(grader_sid)
            check(type(enrollment) is bytes and 0 < len(enrollment) <= 131072)
        revalidate()  # verify all deterministic inputs before any mutation
        when = now()
        deadline = min(when + 900, decode(loaded.grant, _MAX)["body"]["expires_at"])
        check(deadline > when)
        paused = prepare_paused()  # already guarded by exact independently signed admission
        scope = OperatorChallenge(launch, room.native_run_sha256, loaded.plan_sha256, paused,
                                  loaded.manifests, sha256(loaded.grant).hexdigest(),
                                  grader_sid, token_hex(32), when, deadline, trust_mode)
        raw = canonical(challenge_body(scope, now()))
        revalidate()
        check(_grader_sid(launch, trust_mode)==grader_sid)
        grant_slot.publish_new(loaded.grant)
        extra = ()
        if enrollment_slot is not None:
            enrollment_slot.publish_new(enrollment)
            extra = ((enrollment_slot, enrollment),)
        challenge_slot.publish_new(raw)
        for channel, expected in ((grant_slot, loaded.grant), (challenge_slot, raw), *extra):
            with channel.read(131072) as actual:
                check(actual == expected)
        revalidate()
        return paused, sha256(raw).hexdigest()


def _prepare_owner_receipt_directories(config, launch, loaded, revalidate):
    """Create only the two frozen, virgin, private Owner destinations."""
    from ai_commerce.remote.chrome_acquisition import _create_wakehub_private_directory
    from .training_operator_protocol import hx

    ids = tuple(item.turn.round_id for item in loaded.plan.offers)
    check(len(ids)==2 and ids[0] != ids[1] and all(hx(x) for x in ids))
    root = config.parent/_HANDOFF

    def absent(path):
        try:
            path.lstat()
        except FileNotFoundError:
            return
        raise ValueError("TRAINING_OWNER_RECEIPT_DIRECTORY_ALREADY_PRESENT")

    ledger = config.with_name("training-v2.sqlite3")
    revalidate()
    for suffix in ("", "-wal", "-shm", "-journal"):
        absent(ledger.with_name(ledger.name+suffix))
    absent(root)
    _create_wakehub_private_directory(root,launch.windows_sid,revalidate)
    for round_id in ids:
        _create_wakehub_private_directory(root/round_id,launch.windows_sid,revalidate)
    _prove_owner_receipt_destinations(config,launch,loaded,revalidate)


def _prove_owner_receipt_destinations(config, launch, loaded, revalidate):
    from .training_operator_protocol import hx

    ids = tuple(item.turn.round_id for item in loaded.plan.offers)
    check(len(ids)==2 and ids[0] != ids[1] and all(hx(x) for x in ids))
    with ExitStack() as pinned:
        for round_id in ids:
            dst = config.parent/_HANDOFF/round_id/_RECEIPT
            owner, _ = pinned.enter_context(runner._private_access(dst,runner._CODE_ROOT))
            check(owner == launch.windows_sid)
        revalidate()


def _public_grader_enrollment(bootstrap, launch, loaded, *, owner_session, grader_sid, config):
    """One source-derived public bundle; never signer credentials."""
    from ai_commerce.learning.training_objective_grader import _rubric

    roof = runner._CODE_ROOT
    def read(path, limit):
        return _owned_bytes(path, roof, launch.windows_sid, limit)
    owner_public = read(loaded.enrollment.public_signer,8192)
    grader_public = read(loaded.grader.allowed_signers,8192)
    check(sha256(owner_public).hexdigest() == loaded.enrollment.public_signer_sha256
          and sha256(grader_public).hexdigest() == loaded.grader.allowed_signers_sha256)
    rounds, oracles = [], []
    for index, offer in enumerate(loaded.plan.offers,1):
        oracle = read(config.with_name(f"training-v2-oracle-{index}.json"),32768)
        _rubric(oracle, offer.case_sha256, offer.rubric_sha256)
        rounds.append({"manifest":loaded.manifests[index-1],"round_id":offer.turn.round_id,
                       "case_sha256":offer.case_sha256,"rubric_sha256":offer.rubric_sha256})
        oracles.append(oracle)
    profile = {"schema":"TrainingGraderEnrollment.v1", **bootstrap, "owner_sid":launch.windows_sid,
               "grader_sid":grader_sid,"owner_session":owner_session,"run_sha256":launch.owner_room.native_run_sha256,
               "owner_principal":loaded.enrollment.owner_principal,
               "owner_policy_sha256":loaded.enrollment.public_signer_sha256,
               "grader_policy_sha256":loaded.grader.allowed_signers_sha256,
               "verifier_sha256":loaded.grader.ssh_keygen_sha256,"rounds":rounds}
    return canonical({"schema":"TrainingPublicGraderEnrollment.v1","profile":profile,
                      "public_policies":[base64.b64encode(x).decode("ascii") for x in (owner_public,grader_public)],
                      "oracles":[base64.b64encode(x).decode("ascii") for x in oracles]})


def _provision_attended_pilot(bootstrap, release_files):
    """Setup only from an already-elevated exact Owner console.

    First run the non-elevated prepare-room-training-admission read-only
    preflight against the real already-open Owner room. Do not provision
    if that exact browser/custody proof is unavailable.
    Human provisions the fixed local Standard account ht-grader-01 beforehand.
    Its independently held SSH policy uses training-grader-hostops-01; the
    Windows account alias is never a signer or a substitute for the real SID.
    """
    from ai_commerce.hostops_v3 import personal
    from ai_commerce.hostops_v3.security import windows_identity
    from ai_commerce.remote.chrome_acquisition import _current_process_session

    check(os.name == "nt" and sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
          and sys.stdin is not None and sys.stdin.isatty()
          and not any(os.environ.get(k) for k in ("CI","GITHUB_ACTIONS","GITHUB_RUN_ID","GITHUB_EVENT_PATH")))
    raw = runner._supervisor_deployment_value("Run")
    run = personal._parse_supervisor_intent(raw, require_instance=True)
    sid, elevated = windows_identity()
    session = _current_process_session()
    check(run is not None and elevated is True and run["sid"] == sid and run["session"] == session
          and bootstrap == {k:run[k] for k in ("source_sha", "source_digest")})
    grader = installed_local_grader_sid(require_standard=True)
    check(grader != sid)

    def guard():
        check(sys.stdin.isatty() and windows_identity() == (sid, True)
              and runner._supervised_desktop(session, sid) == run["desktop"]
              and runner._supervisor_deployment_value("Run") == raw
              and installed_local_grader_sid() == grader)

    guard()
    check(type(release_files) is dict)
    source = sorted([name,sha256(data).hexdigest()] for name,data in release_files.items())
    check(sha256(json.dumps(source,separators=(",",":")).encode("ascii")).hexdigest() == run["source_digest"])
    provision_fixed_pilot_directories(owner_sid=sid, grader_sid=grader, release_files=release_files,
        release_pin=canonical({k:run[k] for k in ("source_sha","source_digest")}), revalidate=guard)
    guard()
    return canonical({"status":"PILOT_DIRECTORIES_PROVISIONED", "start":False}) + b"\n"


def attended_owner_command(bootstrap, action: str, *, release_files=None) -> bytes:
    """User-run closed command: display unsigned START, or import fixed .sig."""
    check(action in ("provision-room-training", "prepare-room-training-admission", "accept-room-training-admission",
                     "prepare-training-start", "submit-training-start"))
    if action == "provision-room-training":
        return _provision_attended_pilot(bootstrap, release_files)
    check(release_files is None)
    now = lambda: int(time.time())
    with _current_attended_owner(bootstrap) as (runtime, launch, owner_session, run_sha, native_guard):
        config = runtime.path
        if action == "prepare-room-training-admission":
            check(launch.owner_room is not None)
            # Pure readback. Paused ledger creation, admission import, and
            # START remain distinct protected stages, never inferred by this.
            return prepare_owner_training_proposal(
                config=config, repository_root=runner._CODE_ROOT, launch=launch,
                revalidate_owner=native_guard, now=now,
            ).body + b"\n"
        pins = runner._training_owner_setup_pins(runtime.raw[runner._TRAINING_OWNER_SETUP_CONFIG])
        exe = _windows_system_directory() / "OpenSSH" / "ssh-keygen.exe"
        owner = TrainingOwnerEnrollment(pins["owner_principal"], config.with_name("training-v2-owner.allowed_signers"),
            pins["owner_policy_sha256"], exe, pins["verifier_sha256"], pins["grader_principal"],
            pins["grader_policy_sha256"], pins.get("trust_mode", ISOLATED_ACCOUNT))
        grader = TrainingGradeAuthority(pins["grader_principal"], config.with_name("training-v2-grader.allowed_signers"),
                                        pins["grader_policy_sha256"], exe, pins["verifier_sha256"])
        loaded = load_owner_training_inputs(config=config, repository_root=runner._CODE_ROOT, launch=launch,
            enrollment=owner, grader=grader, revalidate_owner=native_guard, now=now)
        check(loaded is not None)
        if action == "accept-room-training-admission":
            check(launch.owner_room is not None)
            body = decode(loaded.grant, _MAX)["body"]
            proposal = prepare_owner_training_proposal(
                config=config, repository_root=runner._CODE_ROOT, launch=launch,
                revalidate_owner=native_guard, now=lambda: body["issued_at"],
            )
            check(canonical(body) == proposal.body and proposal.plan_sha256 == loaded.plan_sha256
                  and proposal.manifests == loaded.manifests)

            def verified_guard():
                native_guard()
                exact = load_owner_training_inputs(
                    config=config, repository_root=runner._CODE_ROOT, launch=launch,
                    enrollment=owner, grader=grader, revalidate_owner=native_guard, now=now,
                )
                check(exact == loaded)
                native_guard()

            if owner.trust_mode == OWNER_LOCAL_TRUE_FLAT:
                from ai_commerce.remote.chrome_acquisition import _create_wakehub_private_directory
                # Prove immutable public policy and rubric before creating the virgin directory.
                from .training_objective_grader import _rubric
                check(runner._prove_training_owner_setup_files(pins,config,runner._CODE_ROOT) == pins)
                for i, offer in enumerate(loaded.plan.offers,1):
                    oracle = _owned_bytes(config.with_name(f"training-v2-oracle-{i}.json"),
                                          runner._CODE_ROOT,launch.windows_sid,32768)
                    _rubric(oracle,offer.case_sha256,offer.rubric_sha256)
                verified_guard()
                _create_wakehub_private_directory(config.parent/_LOCAL_DIRECTORY, launch.windows_sid, verified_guard)

            def prepare_paused():
                _prepare_owner_receipt_directories(config,launch,loaded,verified_guard)
                return initialize_owner_training_paused(
                    config=config, repository_root=runner._CODE_ROOT, launch=launch, proposal=proposal,
                    revalidate_owner=verified_guard, now=now,
                )

            paused, challenge = _stage_owner_room_challenge(
                launch, loaded, now=now, revalidate=verified_guard, prepare_paused=prepare_paused,
                config=config, trust_mode=owner.trust_mode,
                enrollment_material=None if owner.trust_mode == OWNER_LOCAL_TRUE_FLAT else (
                    lambda grader_sid: _public_grader_enrollment(bootstrap, launch, loaded,
                        owner_session=owner_session, grader_sid=grader_sid, config=config)),
            )
            return canonical({"status":"PAUSED", "paused_sha256":paused,
                              "challenge_sha256":challenge}) + b"\n"

        def read(name, limit):
            return _owned_bytes(config.with_name(name), runner._CODE_ROOT, launch.windows_sid, limit)

        check(launch.owner_room is not None)
        args = dict(run_sha256=run_sha, owner_sid=launch.windows_sid, grader_sid=_grader_sid(launch,owner.trust_mode),
                    revalidate=native_guard)
        with ExitStack() as held:
            def slot(direction, name):
                return held.enter_context(_owner_slot(config, owner.trust_mode, direction=direction, slot=name, **args))
            challenge_slot = slot("owner", "challenge")
            raw = held.enter_context(challenge_slot.read(_MAX))
            scope = _scope_from_pinned_bytes(raw, launch, run_sha, now(), owner.trust_mode)
            check(scope.plan_sha256 == loaded.plan_sha256 and scope.manifests == loaded.manifests
                  and scope.grant_sha256 == sha256(loaded.grant).hexdigest()
                  and scope.grader_sid == args["grader_sid"])
            exposed_grant = held.enter_context(slot("owner", "admission").read(_MAX))
            ready = held.enter_context(slot("grader", "ready").read(_MAX))
            check(exposed_grant == loaded.grant and type(ready) is bytes)
            process = GraderProcess(**decode(ready, _MAX)["body"]["process"], elevated=False)
            # READY is a credential/custody proof from the enrolled exclusive
            # grader slot; its process fields are signed, not independently
            # attested for liveness or elevation by this Owner.
            def guard():
                native_guard()
                check(sha256(read("training-v2.sqlite3", 1024 * 1024)).hexdigest() == scope.paused_sha256)

            guard()
            body = start_body(scope, ready=ready, principal=owner.owner_principal, now=now())
            if action == "prepare-training-start":
                with windows_training_verifier_custody(exe, grader.ssh_keygen_sha256) as pinned_verifier:
                    _verify(ready, ready_body(scope, process, owner_session=owner_session,
                                             principal=grader.principal, now=now()),
                            grader.allowed_signers, grader.allowed_signers_sha256,
                            grader.principal, _READY, pinned_verifier)
                guard()
                # Only the closed human signing body; no account, keys, or PII.
                return canonical(body)
            raw_signature = read("training-v2-operator-start.sig", 12288)
            # Standard OpenSSH -Y sign outputs an armored SSH signature.
            lines = raw_signature.decode("ascii").splitlines()
            check(len(lines) >= 3 and lines[0] == "-----BEGIN SSH SIGNATURE-----"
                  and lines[-1] == "-----END SSH SIGNATURE-----")
            sig = base64.b64decode("".join(lines[1:-1]), validate=True)
            check(20 <= len(sig) <= 12288)
            start = canonical({"body":body, "signature_b64":base64.b64encode(raw_signature).decode("ascii")})
            check(verify_operator_start(scope, grant=loaded.grant, ready=ready, start=start,
                  owner=owner, grader=grader, observed_grader=process, owner_session=owner_session,
                  revalidate=guard, now=now).scope == scope)
            guard()
            check(_grader_sid(launch,owner.trust_mode)==scope.grader_sid)
            slot("owner", "start").publish_new(start)
            native_guard()
            return canonical({"status":"OWNER_START_STAGED", "start_sha256":sha256(start).hexdigest()})


def observe_incumbent_signed_start(chrome, room_scope, launch, loaded, *, allow_start):
    """Exact credential/custody, not a foreign-process assertion. One Start CAS."""
    check(type(chrome) is runner._SupervisorChrome and not chrome.hostops
          and launch.owner_room is not None and type(allow_start) is bool)
    run = launch.owner_room.native_run_sha256
    custody = chrome._operational_custody
    context = chrome.sender.project_context
    check(custody is not None and type(context) is tuple and len(context) == 2)
    owner_session = context[0][1]
    config = chrome.runtime.path
    now = lambda: int(time.time())
    trust_mode = loaded.enrollment.trust_mode
    grader_sid = _grader_sid(launch, trust_mode)

    def revalidate():
        check(chrome._operational_custody is custody and chrome.sender.project_context == context
              and not chrome.stop() and _grader_sid(launch, trust_mode) == grader_sid
              and runner._owner_training_launch(chrome, launch.dot_target_sha256, room_scope=room_scope) == launch)
        custody()

    args = dict(run_sha256=run, owner_sid=launch.windows_sid, grader_sid=grader_sid, revalidate=revalidate)
    with ExitStack() as held:
        def read(direction, name):
            slot = held.enter_context(_owner_slot(config, trust_mode, direction=direction, slot=name, **args))
            return held.enter_context(slot.read(_MAX))
        raw, grant = read("owner", "challenge"), read("owner", "admission")
        ready, start = read("grader", "ready"), read("owner", "start")
        if None in (raw, grant, ready, start):
            return None
        scope = _scope_from_pinned_bytes(raw, launch, run, now(), trust_mode)
        check(grant == loaded.grant and scope.plan_sha256 == loaded.plan_sha256
              and scope.manifests == loaded.manifests and scope.grader_sid == grader_sid)
        process_claim = GraderProcess(**decode(ready, _MAX)["body"]["process"], elevated=False)
        operator = verify_operator_start(
            scope, grant=grant, ready=ready, start=start, owner=loaded.enrollment, grader=loaded.grader,
            observed_grader=process_claim, owner_session=owner_session, revalidate=revalidate, now=now,
        )
        state = dict(config=config, repository_root=runner._CODE_ROOT, launch=launch,
                     enrollment=loaded.enrollment, grader=loaded.grader, manifests=scope.manifests,
                     grant=grant, revalidate_owner=revalidate, now=now)
        if read_owner_training_started(**state):
            return operator
        if not allow_start:
            return None

        # Real process proof before first CAS only. Signed provenance can
        # survive the grader exiting normally after its second response.
        if trust_mode == OWNER_LOCAL_TRUE_FLAT:
            image = Path(sys._base_executable).with_name("python.exe")
            process_guard = held.enter_context(hold_grader_process(process_claim, image=image,
                owner_sid=launch.windows_sid, owner_session=owner_session, owner_local=True))
        else:
            process_guard = lambda: None

        def pristine_paused():
            process_guard()
            revalidate()
            check(_grader_sid(launch, trust_mode)==grader_sid)
            paused = _owned_bytes(config.with_name("training-v2.sqlite3"), runner._CODE_ROOT,
                                  launch.windows_sid, 1024 * 1024)
            check(sha256(paused).hexdigest() == scope.paused_sha256)
            revalidate()

        _prove_owner_receipt_destinations(config,launch,loaded,revalidate)
        pristine_paused()
        try:
            set_owner_training_paused(**{**state,"revalidate_owner":pristine_paused},
                                               paused=False, expected_paused=True)
        except ValueError as exc:
            if str(exc) != "TRAINING_PRIVATE_CONTROL_UNKNOWN_READBACK":
                raise
            # Exact readback only, never a second write.
            pass
        check(read_owner_training_started(**state))
        revalidate()
        return operator


def feed_incumbent_room_grade(chrome, room_scope, launch, loaded, operator, observed, *, final):
    """One exact original → one fixed grader slot → native receipt-last."""
    from ai_commerce.learning.training_grade import _exact_grade_binding
    from ai_commerce.learning.training_publication import (
        TrainingPublicationResult, publish_protected_operator_grade,
    )

    check(type(observed) is runner._TrainingObservedOriginal and type(final) is bool
          and operator.scope.launch == launch)
    index = 2 if final else 1
    job = observed.observation
    scope = job.scope
    fixed = loaded.plan.offers[index - 1]
    check(scope.turn == fixed.turn and observed.manifest_sha256 == loaded.manifests[index - 1]
          and scope.owner_room == launch.owner_room and scope.turn.outcome_version == 2)
    arms = observed.witness.outcome.artifact_bytes
    check(type(arms) is tuple and len(arms) == 2
          and all(type(arm) is bytes and 0 < len(arm) <= 8192 for arm in arms))
    request = canonical({
        "schema":"TrainingOperatorGradeRequest.v1", "challenge_sha256":operator.challenge_sha256,
        "index":index, "manifest_sha256":observed.manifest_sha256,
        "binding":_exact_grade_binding(job.pilot, observed.witness, scope, job.grader),
        "arms_b64":[base64.b64encode(arm).decode("ascii") for arm in arms],
        "not_before":scope.not_before,
    })

    def reobserve():
        return observe_incumbent_signed_start(chrome, room_scope, launch, loaded, allow_start=False)

    def guard():
        observed.revalidate()
        check(reobserve() == operator)
        observed.revalidate()

    args = dict(run_sha256=operator.scope.run_sha256, owner_sid=launch.windows_sid,
                grader_sid=operator.scope.grader_sid, revalidate=guard)
    with _owner_slot(chrome.runtime.path, operator.scope.trust_mode, direction="owner", slot=f"request-{index}", **args) as channel:
        with channel.read(65536) as prior:
            check(prior is None or prior == request)
        if prior is None:
            channel.publish_new(request)
        with channel.read(65536) as current:
            check(current == request)
    with _owner_slot(chrome.runtime.path, operator.scope.trust_mode, direction="grader", slot=f"response-{index}", **args) as channel:
        with channel.read(_MAX) as signed:
            if signed is None:
                return "WAIT"
            oracle_path = chrome.runtime.path.with_name(f"training-v2-oracle-{index}.json")
            oracle = _owned_bytes(oracle_path, runner._CODE_ROOT, launch.windows_sid, 32768)
            check(sha256(oracle).hexdigest() == scope.rubric_sha256)
            outcome = publish_protected_operator_grade(
                chrome, observed, signed, oracle_raw=oracle, operator=operator,
                reobserve_operator=reobserve, repository_root=runner._CODE_ROOT,
            )
    return "READY" if outcome in (TrainingPublicationResult.PUBLISHED, TrainingPublicationResult.OBSERVED) else "HOLD"


def observe_incumbent_training_account(chrome, *, repository_root: Path, dot_url: str) -> str:
    """Observe—not enroll—the already protected literal account on the exact tab.

    Reuse the authentic historical USER anchor only as a selector. The
    returned value must be a genuine literal account, not a room/OS identity.
    Nothing opens, navigates, rebinds, or sends from this function.
    """
    from dataclasses import replace

    check(type(chrome) is runner._SupervisorChrome and repository_root == runner._CODE_ROOT
          and not chrome.hostops and not chrome.stop())
    original = chrome._operational_custody
    current_run = chrome._operational_run_sha256
    sender = chrome.sender
    context, observer = sender.project_context, sender.adapter
    runtime = chrome.runtime
    check(original is not None and runner._chrome_digest(current_run) and
          type(context) is tuple and len(context) == 2
          and type(observer) is runner.LocalChromeDoorbellAdapter and not observer.allow_submit)
    target = runner.cdp_doorbell._validate_dot_target_url(
        dot_url, expected_sha256=runner.cdp_doorbell._OWNER_DOT_URL_SHA256)
    launch = runner._owner_training_launch(chrome, target)  # Literal enrollment is already required.
    initial = chrome._lifecycle_snapshot()
    state, browser = sender._owner_snapshot()
    check(state == "OWNED" and initial[0] == "OWNED" and not initial[2]
          and sender._matches_owner(initial, *context))
    _, created = runner._owned_chrome_process(browser[4], browser[5])
    generation = runner._check_project_browser_generation(browser, created)

    def guard():
        check(original is chrome._operational_custody and current_run == chrome._operational_run_sha256
              and not chrome.stop() and sender.project_context == context and chrome.runtime is runtime)
        original()
        check(runner._owner_training_launch(chrome, target) == launch)
        observed_state, actual_browser = sender._owner_snapshot()
        check(observed_state == "OWNED" and runner._same_project_browser(browser, actual_browser)
              and sender._same_lifecycle(initial, chrome._lifecycle_snapshot()))
        runner._check_project_browser_generation(actual_browser, created, native_created=generation)

    guard()
    anchor = runner._a03_owner_room_journal_anchor(runtime)
    check(anchor.target_sha256 == target)
    binding = replace(runtime.registration.binding, chat_url=dot_url)
    literal, _ = observer.observe_open_dot_owner_account(
        binding=binding, owner_user_ref=anchor.owner_user_ref, revalidate=guard)
    guard()
    check(type(literal) is str and literal == launch.account_id)
    return literal
