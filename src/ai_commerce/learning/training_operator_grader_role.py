"""Read the exact grader-owned enrollment and run one attended two-round actor."""
from base64 import b64decode
from contextlib import ExitStack
from hashlib import sha256
from tempfile import TemporaryDirectory
import os
from pathlib import Path
import time

from ai_commerce.hostops_v3.contract import canonical, decode, shape
from ai_commerce.hostops_v3.security import windows_identity
from ai_commerce.learning.training_admission import (
    TrainingLaunchBinding, TrainingOwnerEnrollment, verify_training_admission,
)
from ai_commerce.learning.training_grade import TrainingGradeAuthority
from ai_commerce.learning.training_identity import TrainingOwnerRoomIdentity
from ai_commerce.learning.training_operator_native import installed_local_grader_sid
from ai_commerce.learning.training_operator_exchange import hold_directional_slot, registered_owner_peer
from ai_commerce.learning.training_operator_grader import run_attended_grader
from ai_commerce.learning.training_operator_protocol import OperatorChallenge, GraderProcess, challenge_body, check, hx
from ai_commerce.learning.training_owner_local import _owned_bytes
from ai_commerce.learning.training_verifier_custody import _windows_system_directory, windows_training_verifier_custody
from ai_commerce.remote.chrome_acquisition import _enrollment_operator, _create_wakehub_private_directory


def _self_created_filetime():
    import ctypes as c
    from ctypes import wintypes as w
    k = c.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype = w.HANDLE
    k.GetProcessTimes.argtypes = (w.HANDLE,) + (c.POINTER(w.FILETIME),) * 4
    k.GetProcessTimes.restype = w.BOOL
    created, exited, cpu0, cpu1 = (w.FILETIME() for _ in range(4))
    check(k.GetProcessTimes(k.GetCurrentProcess(), c.byref(created), c.byref(exited),
                            c.byref(cpu0), c.byref(cpu1)))
    return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)


def _read_owner_enrollment(*, bootstrap, owner_sid, grader_sid, root, guard):
    from ai_commerce.learning.training_objective_grader import _rubric

    # The initial advisory read is not authority; signed canonical data plus
    # held exact-provisioned OS ownership is independently validated below.
    args = dict(run_sha256=None, owner_sid=owner_sid, grader_sid=grader_sid, revalidate=guard)
    with ExitStack() as held:
        def read(slot, limit):
            lane = held.enter_context(hold_directional_slot(direction="owner",slot=slot,**args))
            return held.enter_context(lane.read(limit))
        raw, challenge, grant = read("enrollment",131072), read("challenge",24576),read("admission",24576)
        check(all(type(x) is bytes for x in (raw,challenge,grant)))
        bundle = decode(raw,131072)
        shape(bundle,"schema profile public_policies oracles")
        plan = bundle["profile"]
        shape(plan,"schema source_sha source_digest owner_sid grader_sid owner_session run_sha256 "
                   "owner_principal owner_policy_sha256 grader_policy_sha256 verifier_sha256 rounds")
        check(raw == canonical(bundle) and bundle["schema"] == "TrainingPublicGraderEnrollment.v1"
              and plan["schema"] == "TrainingGraderEnrollment.v1" and plan["owner_sid"] == owner_sid
              and plan["grader_sid"] == grader_sid and all(plan.get(k)==v for k,v in bootstrap.items())
              and type(plan["rounds"]) is list and len(plan["rounds"])==2
              and type(bundle["public_policies"]) is list and len(bundle["public_policies"])==2
              and type(bundle["oracles"]) is list and len(bundle["oracles"])==2)
        value = decode(challenge,24576)
        room = value["owner_room"]
        shape(room,"native_run_sha256 anchor_sha256")
        check(room["native_run_sha256"] == plan["run_sha256"])
        launch = TrainingLaunchBinding(bootstrap["source_sha"],value["instance"],owner_sid,None,
                  value["route_generation"],value["dot_target_sha256"],
                  TrainingOwnerRoomIdentity(room["native_run_sha256"],room["anchor_sha256"]))
        manifests = tuple(x["manifest"] for x in plan["rounds"])
        scope = OperatorChallenge(launch,plan["run_sha256"],value["plan_sha256"],value["paused_sha256"],
                  manifests,sha256(grant).hexdigest(),grader_sid,value["nonce"],value["issued_at"],value["expires_at"])
        check(challenge == canonical(challenge_body(scope,int(time.time()))))
        owner_key, grader_key = (b64decode(x,validate=True) for x in bundle["public_policies"])
        check(sha256(owner_key).hexdigest()==plan["owner_policy_sha256"]
              and sha256(grader_key).hexdigest()==plan["grader_policy_sha256"])
        descriptor = grader_key.decode("ascii").splitlines()
        words = descriptor[0].split() if len(descriptor)==1 else []
        check(len(words)==3 and words[:2]==["training-grader-hostops-01","ssh-ed25519"])
        public = (" ".join(words[1:])+"\n").encode("ascii")
        oracle_files = tuple(b64decode(x,validate=True) for x in bundle["oracles"])
        for fixed, oracle in zip(plan["rounds"],oracle_files,strict=True):
            shape(fixed,"manifest round_id case_sha256 rubric_sha256")
            check(all(hx(v) for v in fixed.values()))
            _rubric(oracle,fixed["case_sha256"],fixed["rubric_sha256"])
        exe = _windows_system_directory()/"OpenSSH"/"ssh-keygen.exe"
        with TemporaryDirectory(prefix="training-grader-enroll-",dir=root) as scratch:
            owner_file, grader_file = Path(scratch)/"o",Path(scratch)/"g"
            owner_file.write_bytes(owner_key)
            grader_file.write_bytes(grader_key)
            owner = TrainingOwnerEnrollment(plan["owner_principal"],owner_file,plan["owner_policy_sha256"],
                      exe,plan["verifier_sha256"],"training-grader-hostops-01",plan["grader_policy_sha256"])
            grader = TrainingGradeAuthority("training-grader-hostops-01",grader_file,
                      plan["grader_policy_sha256"],exe,plan["verifier_sha256"])
            with windows_training_verifier_custody(exe,plan["verifier_sha256"]):
                verify_training_admission(grant,owner,launch,manifests,grader,now=int(time.time()))
        guard()
        return (("owner.allowed_signers",owner_key),("grader.allowed_signers",grader_key),
                ("training-grader.pub",public),("oracle-1.json",oracle_files[0]),("oracle-2.json",oracle_files[1]),
                ("enrollment.json",canonical(plan)))


def enroll_attended_grader(*, bootstrap, installed_root):
    """One Standard-user profile, public material only, fixed CREATE_NEW."""
    from ai_commerce.wakehub_runtime import runner

    local,session,sid = _enrollment_operator(attended=True)
    check(windows_identity()==(sid,False) and sid==installed_local_grader_sid(require_standard=True))
    owner = registered_owner_peer(sid)
    check(owner != sid)

    def guard():
        check(_enrollment_operator(attended=True)==(local,session,sid)
              and windows_identity()==(sid,False) and registered_owner_peer(sid)==owner)

    files = _read_owner_enrollment(bootstrap=bootstrap,owner_sid=owner,grader_sid=sid,root=local,guard=guard)
    folder = local/"AI-Commerce"/"TrainingGrader"
    if not folder.parent.exists():
        _create_wakehub_private_directory(folder.parent,sid,guard)
    _create_wakehub_private_directory(folder,sid,guard)
    for name, expected in files:
        guard()
        path = folder/name
        with runner._private_access(path,installed_root) as (actual,opened):
            check(actual == sid)
            fd = opened.open(path.name,os.O_WRONLY|os.O_CREAT|os.O_EXCL)
            with os.fdopen(fd,"wb") as stream:
                stream.write(expected)
                stream.flush()
                os.fsync(stream.fileno())
        check(_owned_bytes(path,installed_root,sid,len(expected))==expected)
    guard()


def run_enrolled_grader(*, bootstrap: dict, installed_root: Path, image: Path):
    check(os.name == "nt" and type(bootstrap) is dict and set(bootstrap) == {"source_sha","source_digest"}
          and hx(bootstrap["source_sha"],40) and hx(bootstrap["source_digest"]))
    local, session, sid = _enrollment_operator(attended=True)
    check(windows_identity() == (sid, False))
    folder = local / "AI-Commerce" / "TrainingGrader"

    def read(name, limit):
        return _owned_bytes(folder / name, installed_root, sid, limit)

    raw_plan = read("enrollment.json", 32768)
    plan = decode(raw_plan, 32768)
    shape(plan, "schema source_sha source_digest owner_sid grader_sid owner_session run_sha256 "
                 "owner_principal owner_policy_sha256 grader_policy_sha256 verifier_sha256 rounds")
    check(raw_plan == canonical(plan) and plan["schema"] == "TrainingGraderEnrollment.v1"
          and all(plan[k] == v for k, v in bootstrap.items()) and plan["grader_sid"] == sid == installed_local_grader_sid(require_standard=True)
          and type(plan["owner_session"]) is int and 0 < plan["owner_session"]
          and plan["owner_session"] != session and plan["owner_sid"] != sid
          and all(hx(plan[k]) for k in ("run_sha256","owner_policy_sha256","grader_policy_sha256","verifier_sha256"))
          and type(plan["rounds"]) is list and len(plan["rounds"]) == 2)
    exe = _windows_system_directory() / "OpenSSH" / "ssh-keygen.exe"
    signer_names = ("owner.allowed_signers","grader.allowed_signers","training-grader.pub")
    policy = tuple(read(name, 8192) for name in signer_names)
    check(tuple(sha256(data).hexdigest() for data in policy[:2]) ==
          (plan["owner_policy_sha256"],plan["grader_policy_sha256"]))
    owner = TrainingOwnerEnrollment(plan["owner_principal"], folder / signer_names[0],
        plan["owner_policy_sha256"], exe, plan["verifier_sha256"], "training-grader-hostops-01",
        plan["grader_policy_sha256"])
    grader = TrainingGradeAuthority("training-grader-hostops-01", folder / signer_names[1],
                                  plan["grader_policy_sha256"], exe, plan["verifier_sha256"])
    pinned_rounds = []
    manifests = []
    for i,item in enumerate(plan["rounds"],1):
        shape(item, "manifest round_id case_sha256 rubric_sha256")
        check(all(hx(x) for x in item.values()))
        oracle = read(f"oracle-{i}.json",32768)
        check(sha256(oracle).hexdigest() == item["rubric_sha256"])
        pinned_rounds.append((item["round_id"],item["case_sha256"],item["rubric_sha256"],oracle))
        manifests.append(item["manifest"])

    def role_guard():
        check(windows_identity() == (sid, False) and read("enrollment.json",32768) == raw_plan
              and tuple(read(name,8192) for name in signer_names) == policy)

    def read_owner(name):
        with hold_directional_slot(run_sha256=plan["run_sha256"], owner_sid=plan["owner_sid"], grader_sid=sid,
                                   direction="owner", slot=name, revalidate=role_guard) as slot:
            with slot.read(24576) as raw:
                check(type(raw) is bytes)
                return raw

    challenge = read_owner("challenge")
    grant = read_owner("admission")
    value = decode(challenge,24576)
    room = value["owner_room"]
    shape(room, "native_run_sha256 anchor_sha256")
    check(room["native_run_sha256"] == plan["run_sha256"])
    launch = TrainingLaunchBinding(value["source_sha"], value["instance"], plan["owner_sid"],
                                   None, value["route_generation"], value["dot_target_sha256"],
                                   TrainingOwnerRoomIdentity(room["native_run_sha256"], room["anchor_sha256"]))
    scope = OperatorChallenge(launch, plan["run_sha256"], value["plan_sha256"], value["paused_sha256"],
        tuple(manifests), sha256(grant).hexdigest(), sid, value["nonce"], value["issued_at"], value["expires_at"])
    check(launch.source_sha == plan["source_sha"] and challenge == canonical(challenge_body(scope,int(time.time()))))
    from ai_commerce.learning.training_verifier_custody import windows_training_verifier_custody
    with windows_training_verifier_custody(exe, plan["verifier_sha256"]):
        verify_training_admission(grant,owner,launch,scope.manifests,grader,now=int(time.time()))
    check(image.is_absolute() and image.resolve(strict=True) == image and 0 < image.stat().st_size <= 64*1024*1024)
    current = GraderProcess(sid,session,os.getpid(),_self_created_filetime(),sha256(image.read_bytes()).hexdigest(),False)

    def guard():
        role_guard()
        challenge_body(scope,int(time.time()))

    run_attended_grader(scope=scope, process=current, owner_session=plan["owner_session"], owner=owner, grader=grader,
                       pinned_rounds=tuple(pinned_rounds), public=folder / signer_names[2],
                       private_directory=folder, revalidate=guard)


def run_owner_local_grader(*, bootstrap, image):
    """Same-account, separate exact-source deterministic actor; never OS-isolated."""
    from ai_commerce.hostops_v3 import personal
    from ai_commerce.wakehub_runtime import runner
    from .training_admission import OWNER_LOCAL_TRUE_FLAT
    from .training_operator_exchange import hold_operator_slot, _LOCAL_DIRECTORY
    from .training_owner_local import load_owner_training_inputs
    from .training_objective_grader import _rubric

    check(os.name == "nt" and type(bootstrap) is dict
          and set(bootstrap) == {"source_sha", "source_digest"})
    local, session, sid = _enrollment_operator(attended=True)
    check(windows_identity() == (sid, False))
    raw_run = runner._supervisor_deployment_value("Run")
    run = personal._parse_supervisor_intent(raw_run, require_instance=True)
    check(run is not None and bootstrap == {k:run[k] for k in bootstrap}
          and run["sid"] == sid and run["session"] == session
          and image.is_absolute() and image.resolve(strict=True) == image
          and 0 < image.stat().st_size <= 64*1024*1024)
    actual_owner, desktop = runner._supervisor_owner_session(project_run=run)
    check(actual_owner == (local, session, sid) and desktop == run["desktop"])
    config = local / "AI-Commerce" / runner._RUNTIME_CONFIG_LOCATIONS[0]
    check(config == Path(run["config"]))
    root = runner._CODE_ROOT
    raw, config_bytes = runner._read_owned_json_snapshot(config, root)
    runtime = runner._read_runtime_config(config,root)
    check(runtime.path == config and runtime.raw == raw and runtime.principal == sid
          and runtime.registration.project_only and runtime.project is not None
          and runtime.project.account_id is None)
    pins = runner._training_owner_setup_pins(raw[runner._TRAINING_OWNER_SETUP_CONFIG])
    check(pins.get("trust_mode") == OWNER_LOCAL_TRUE_FLAT)
    policy = runner._read_a03_brain_standing_policy(runtime)
    check(policy is not None and policy.owner_room is not None)
    run_sha = sha256(raw_run.encode("utf-8")).hexdigest()
    launch = TrainingLaunchBinding(run["source_sha"], run["instance"], sid, None,
        runtime.registration.binding.generation, runner.cdp_doorbell._OWNER_DOT_URL_SHA256,
        TrainingOwnerRoomIdentity(run_sha, policy.owner_room.commitment))
    def guard():
        check(windows_identity() == (sid,False) and _enrollment_operator(attended=True) == (local,session,sid)
              and runner._supervisor_deployment_value("Run") == raw_run and runner._supervisor_active()
              and runner._supervisor_deployment_value("StartPending") is None
              and runner._supervisor_deployment_value("UpgradePending") is None
              and runner._supervised_desktop(session,sid) == desktop
              and runner._read_owned_json_snapshot(config,root) == (raw,config_bytes))
        if run.get("project_issue_config") is not None:
            runner._project_issue_run_config_pin(config,root,actual_owner,run)
        else:
            check(runner._deployment_config(config,root,actual_owner)[0] == run["config_digest"])
        check(runner._prove_training_owner_setup_files(pins,config,root) == pins
              and runner._read_a03_brain_standing_policy(runtime) == policy)

    guard()
    exe = _windows_system_directory() / "OpenSSH" / "ssh-keygen.exe"
    owner = TrainingOwnerEnrollment(pins["owner_principal"],config.with_name("training-v2-owner.allowed_signers"),
        pins["owner_policy_sha256"],exe,pins["verifier_sha256"],pins["grader_principal"],
        pins["grader_policy_sha256"],OWNER_LOCAL_TRUE_FLAT)
    grader = TrainingGradeAuthority(pins["grader_principal"],config.with_name("training-v2-grader.allowed_signers"),
        pins["grader_policy_sha256"],exe,pins["verifier_sha256"])
    loaded = load_owner_training_inputs(config=config,repository_root=root,launch=launch,
        enrollment=owner,grader=grader,revalidate_owner=guard,now=lambda:int(time.time()))
    check(loaded is not None)
    with hold_operator_slot(trust_mode=OWNER_LOCAL_TRUE_FLAT,config=config,repository_root=root,
            role="grader",run_sha256=run_sha,owner_sid=sid,grader_sid=sid,
            direction="owner",slot="challenge",revalidate=guard) as channel:
        with channel.read(24576) as challenge:
            check(type(challenge) is bytes)
            value = decode(challenge,24576)
            scope = OperatorChallenge(launch,run_sha,loaded.plan_sha256,value["paused_sha256"],
                loaded.manifests,sha256(loaded.grant).hexdigest(),sid,value["nonce"],
                value["issued_at"],value["expires_at"],OWNER_LOCAL_TRUE_FLAT)
            check(challenge == canonical(challenge_body(scope,int(time.time()))))
    rounds = []
    for i,offer in enumerate(loaded.plan.offers,1):
        oracle = _owned_bytes(config.with_name(f"training-v2-oracle-{i}.json"),root,sid,32768)
        _rubric(oracle,offer.case_sha256,offer.rubric_sha256)
        rounds.append((offer.turn.round_id,offer.case_sha256,offer.rubric_sha256,oracle))
    public_policy = _owned_bytes(grader.allowed_signers,root,sid,8192)
    fields = public_policy.decode("ascii").splitlines()
    words = fields[0].split() if len(fields)==1 else []
    check(len(words)==3 and words[:2]==[grader.principal,"ssh-ed25519"]
          and sha256(public_policy).hexdigest()==grader.allowed_signers_sha256)
    current = GraderProcess(sid,session,os.getpid(),_self_created_filetime(),
                            sha256(image.read_bytes()).hexdigest(),False)
    folder = config.parent / _LOCAL_DIRECTORY
    guard()
    # Only the public key form is passed to the grader agent. No owner key
    # is opened or requested by this process; owner signature remains attended.
    with TemporaryDirectory(prefix="grader-public-",dir=folder) as scratch:
        private = Path(scratch)
        public = private/"training-grader.pub"
        public.write_bytes((" ".join(words[1:])+"\n").encode("ascii"))
        guard()
        run_attended_grader(scope=scope,process=current,owner_session=session,owner=owner,grader=grader,
            pinned_rounds=tuple(rounds),public=public,private_directory=private,
            revalidate=guard,config=config,repository_root=root)
