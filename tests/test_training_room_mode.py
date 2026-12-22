from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from ai_commerce.hostops_v3.contract import canonical
from ai_commerce.learning import training_admission as admission
from ai_commerce.learning.training_grade import TrainingGradeAuthority, native_manifest_sha256
from ai_commerce.learning.training_identity import TrainingOwnerRoomIdentity
from ai_commerce.remote import cdp_doorbell as cdp


def test_room_admission_scope_preserves_literal_and_namespaces(tmp_path, monkeypatch):
    exe = tmp_path / "ssh-keygen"
    owner = admission.TrainingOwnerEnrollment(
        "training-owner-user", tmp_path / "owner", "3"*64, exe, "4"*64,
        "training-grader-hostops-01", "5"*64,
    )
    grader = TrainingGradeAuthority(owner.independent_grader_principal, tmp_path/"grader", "5"*64, exe, "4"*64)
    literal = admission.TrainingLaunchBinding("a"*40, "12345678-1234-1234-1234-123456789abc",
                                              "S-1-5-21-1000", "owner", 1, "b"*64)
    room = replace(literal, account_id=None, owner_room=TrainingOwnerRoomIdentity("c"*64, "d"*64))
    manifests = ("1"*64, "2"*64)

    def body(launch):
        return admission.prepare_training_admission_body(
            owner, launch, manifests, grader, issued_at=100, expires_at=200, now=150,
        )
    assert body(literal)["binding"]["account_id"] == "owner"
    assert "owner_room" not in body(literal)["binding"]
    assert body(room)["binding"]["owner_room"] == {"native_run_sha256":"c"*64,"anchor_sha256":"d"*64}
    assert "account_id" not in body(room)["binding"]
    monkeypatch.setattr(admission, "_pinned_file", lambda path, *_: (
        owner.owner_principal+" ssh-ed25519 O" if path == owner.public_signer
        else grader.principal+" ssh-ed25519 G"
    ).encode())
    calls = []
    monkeypatch.setattr(admission, "verify_signature", lambda *a: calls.append(a[4]))

    def verify(launch, origin):
        admission.verify_training_admission(
            canonical({"body":body(origin),"signature_b64":"synthetic-only"}),
            owner, launch, manifests, grader, now=150,
        )
    verify(literal, literal)
    verify(room, room)
    assert calls == [admission._NAMESPACE, admission._ROOM_NAMESPACE]
    for wrong in (literal, replace(room, account_id="owner"),
                  replace(room, owner_room=TrainingOwnerRoomIdentity("a"*64, "d"*64)),
                  replace(room, owner_room=TrainingOwnerRoomIdentity("c"*64, "a"*64)),
                  replace(room, source_sha="e"*40)):
        with pytest.raises(ValueError, match="TRAINING_ADMISSION_UNVERIFIED"):
            verify(wrong, room)
    assert len(calls) == 2


def test_manifest_no_room_and_literal_reuse():
    turn = cdp.TrainingDotReturn("1"*64,"2"*64,"3"*64,("4"*64,"5"*64))
    authority = TrainingGradeAuthority("grader", Path("p"), "6"*64, Path("k"), "7"*64)
    options = dict(source_sha="a"*40, case_sha256="8"*64, rubric_sha256="9"*64, payload_sha256="0"*64,
                   dot_target_sha256="b"*64, route_generation=9, blind_map_sha256="c"*64, not_before=1,
                   authority=authority)
    legacy = sha256(canonical(["TrainingNativeAttempt.v1",turn.request_manifest(),"a"*40,"8"*64,
                               "9"*64,"0"*64,"b"*64,"owner",9,"c"*64,1,"grader","6"*64,"7"*64])).hexdigest()
    assert native_manifest_sha256(turn, account_id="owner", **options) == legacy
    room = TrainingOwnerRoomIdentity("d"*64, "e"*64)
    commits = {legacy}
    for scope in (room, replace(room, native_run_sha256="f"*64), replace(room, anchor_sha256="f"*64)):
        commits.add(native_manifest_sha256(turn, account_id=None, owner_room=scope, **options))
    assert len(commits) == 4
    with pytest.raises(ValueError):
        native_manifest_sha256(turn, account_id="owner", owner_room=room, **options)


def test_ht_scope_cannot_open_browser_on_mixed_or_other_route(monkeypatch):
    monkeypatch.setattr(cdp, "_is_windows", lambda: True)
    target = cdp._OWNER_DOT_URL_SHA256
    monkeypatch.setattr(cdp, "_validate_dot_target_url", lambda url, **kwargs: target)
    anchor = cdp.A03OwnerRoomAnchor(target, "Sentinel_"+"1"*32, "2"*64,"3"*64)
    room = cdp.TrainingRoomTurnScope(anchor,"4"*64,"5"*40)
    a03 = cdp.A03RoomTurnScope(anchor,"4"*64,"5"*40)
    adapter = cdp.LocalChromeDoorbellAdapter(allow_submit=True)
    route = cdp.ResolvedBinding("decision-project", 1, "https://chatgpt.com", "http://127.0.0.1:9444")
    def fail():
        pytest.fail("Cross-lane scope reached browser/authority boundary")
    args = dict(binding=route, dot_url="synthetic", message="synthetic", revalidate=fail)
    training = cdp.TrainingDotReturn("1"*64,"2"*64,"3"*64,("4"*64,"5"*64))
    for more, expected in (
        (dict(training_room_scope=room), "TRAINING_DOT_REQUEST_INVALID"),
        (dict(training_room_scope=room, training_send=training, account_id="literal"), "TRAINING_DOT_REQUEST_INVALID"),
        (dict(training_room_scope=a03, training_send=training), "TRAINING_DOT_REQUEST_INVALID"),
        (dict(a03_room_scope=a03, training_send=training), "A03_BRAIN_DOT_REQUEST_INVALID"),
    ):
        assert adapter.dot_decision_ui(**args, **more).code == expected


def test_attended_room_accepts_only_exact_signed_plan_and_paused_initializer(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from types import SimpleNamespace as NS
    from ai_commerce.learning import training_operator_owner as operator

    config = tmp_path / "owner-config.json"
    launch = admission.TrainingLaunchBinding(
        "a"*40, "12345678-1234-1234-1234-123456789abc", "S-1-5-21-1000", None, 1, "b"*64,
        TrainingOwnerRoomIdentity("c"*64, "d"*64),
    )
    body = {"issued_at": 10, "expires_at": 1810, "test_exact": True}
    grant = canonical({"body": body, "signature_b64": "synthetic"})
    proposal = NS(body=canonical(body), plan_sha256="1"*64, manifests=("2"*64,"3"*64))
    loaded = NS(grant=grant, plan_sha256=proposal.plan_sha256, manifests=proposal.manifests)
    runtime = NS(path=config, raw={operator.runner._TRAINING_OWNER_SETUP_CONFIG: {}})
    effects = []

    @contextmanager
    def scope(_):
        yield runtime, launch, 1, "c"*64, lambda: None

    monkeypatch.setattr(operator, "_current_attended_owner", scope)
    monkeypatch.setattr(operator, "_windows_system_directory", lambda: tmp_path)
    monkeypatch.setattr(operator.runner, "_training_owner_setup_pins", lambda _: {
        "owner_principal":"training-owner-human","grader_principal":"training-grader-hostops-01",
        "owner_policy_sha256":"4"*64,"grader_policy_sha256":"5"*64,"verifier_sha256":"6"*64,
    })
    monkeypatch.setattr(operator, "prepare_owner_training_proposal", lambda **kw: proposal)
    monkeypatch.setattr(operator, "load_owner_training_inputs", lambda **kw: loaded)

    def initialize(**kw):
        assert kw["launch"] == launch and kw["config"] == config and kw["proposal"] == proposal
        kw["revalidate_owner"]()
        effects.append("paused-only")
        return "7"*64

    monkeypatch.setattr(operator, "_prepare_owner_receipt_directories", lambda *a:None)
    monkeypatch.setattr(operator, "initialize_owner_training_paused", initialize)
    monkeypatch.setattr(operator, "_stage_owner_room_challenge", lambda *a, **kw:
                        (kw["prepare_paused"](), "8"*64))
    assert operator.attended_owner_command({}, "prepare-room-training-admission") == proposal.body + b"\n"
    assert not effects
    assert operator.attended_owner_command({}, "accept-room-training-admission") == (
        canonical({"status":"PAUSED","paused_sha256":"7"*64,"challenge_sha256":"8"*64}) + b"\n"
    )
    assert effects == ["paused-only"]
    loaded.manifests = ("2"*64, "8"*64)
    with pytest.raises(ValueError):
        operator.attended_owner_command({}, "accept-room-training-admission")
    assert effects == ["paused-only"]


def test_initial_exchange_is_no_replace_and_admission_precedes_challenge(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace as NS
    from ai_commerce.learning import training_operator_owner as op

    owner_sid, grader_sid = "S-1-5-21-1000", "S-1-5-21-1001"
    launch = admission.TrainingLaunchBinding(
        "a"*40, "12345678-1234-1234-1234-123456789abc", owner_sid, None, 1, "b"*64,
        TrainingOwnerRoomIdentity("c"*64, "d"*64),
    )
    store, effects = {}, []

    class Slot:
        def __init__(self, key):
            self.key = key
        @contextmanager
        def read(self, bound):
            yield store.get(self.key)
        def publish_new(self, data):
            assert self.key not in store
            store[self.key] = data
            effects.append(self.key)

    @contextmanager
    def hold(*, owner_sid, grader_sid, direction, slot, run_sha256, revalidate):
        assert run_sha256 == "c"*64 and owner_sid != grader_sid
        revalidate()
        yield Slot((direction, slot))

    monkeypatch.setattr(op, "installed_local_grader_sid", lambda **kw: grader_sid)
    monkeypatch.setattr(op, "hold_directional_slot", hold)
    loaded = NS(grant=canonical({"body":{"expires_at":200}}), plan_sha256="1"*64, manifests=("2"*64,"3"*64))
    def paused():
        effects.append("paused")
        return "7"*64
    params = dict(now=lambda:100, revalidate=lambda:None, prepare_paused=paused)
    for occupied in (("owner","request-2"),("grader","response-2")):
        store[occupied] = b"retained prior effect"
        with pytest.raises(ValueError):
            op._stage_owner_room_challenge(launch,loaded,**params)
        assert effects == [] and store[occupied] == b"retained prior effect"
        del store[occupied]
    def invalid(_):
        raise ValueError("synthetic invalid frozen oracle")
    with pytest.raises(ValueError,match="invalid frozen oracle"):
        op._stage_owner_room_challenge(launch,loaded,enrollment_material=invalid,**params)
    assert effects == [] and not store
    result = op._stage_owner_room_challenge(launch, loaded, **params)
    assert effects == ["paused", ("owner","admission"), ("owner","challenge")]
    assert result == ("7"*64, sha256(store[("owner","challenge")]).hexdigest())
    with pytest.raises(ValueError):
        op._stage_owner_room_challenge(launch, loaded, **params)
    assert effects == ["paused", ("owner","admission"), ("owner","challenge")]


@pytest.mark.parametrize('flat',[False,True])
def test_incumbent_room_start_is_exact_and_same_sid_or_missing_ready_has_no_cas(monkeypatch, tmp_path, flat):
    from contextlib import contextmanager
    from types import SimpleNamespace as NS
    from ai_commerce.learning import training_operator_owner as op, training_operator_protocol as proto
    from ai_commerce.wakehub_runtime import runner as r

    owner_sid, grader_sid = "S-1-5-21-1000", "S-1-5-21-1001"
    mode = admission.OWNER_LOCAL_TRUE_FLAT if flat else admission.ISOLATED_ACCOUNT
    if flat: grader_sid = owner_sid
    target = cdp._OWNER_DOT_URL_SHA256
    anchor = cdp.A03OwnerRoomAnchor(target,"Sentinel_"+"1"*32,"2"*64,"3"*64)
    room = cdp.TrainingRoomTurnScope(anchor,"4"*64,"a"*40)
    launch = admission.TrainingLaunchBinding(
        "a"*40,"12345678-1234-1234-1234-123456789abc",owner_sid,None,1,target,
        TrainingOwnerRoomIdentity(room.native_run_sha256,anchor.commitment),
    )
    runtime = NS(path=tmp_path/"owner.json")
    chrome = r._SupervisorChrome(runtime, NS(project_context=((tmp_path,1,owner_sid),"desktop")), {}, lambda:False)
    chrome._operational_custody = lambda:None
    grant, paused = b"synthetic-only", b"paused"
    sc = proto.OperatorChallenge(launch,room.native_run_sha256,"5"*64,sha256(paused).hexdigest(),
                                 ("6"*64,"7"*64),sha256(grant).hexdigest(),grader_sid,"8"*64,100,200,mode)
    process = proto.GraderProcess(grader_sid,1 if flat else 2,123,456,"9"*64,False)
    ready = canonical({"body":proto.ready_body(sc,process,owner_session=1,
                       principal="training-grader-hostops-01",now=150),"signature_b64":"test"})
    start = canonical({"body":proto.start_body(sc,ready=ready,principal="training-owner-user",now=150),
                       "signature_b64":"test"})
    roles = {("owner","challenge"):canonical(proto.challenge_body(sc,150)),
             ("owner","admission"):grant,("grader","ready"):ready,("owner","start"):start}
    loaded = NS(grant=grant,plan_sha256=sc.plan_sha256,manifests=sc.manifests,enrollment=NS(trust_mode=mode),grader=object())
    transitions, finished = [], []

    @contextmanager
    def hold(*, run_sha256, owner_sid, grader_sid, direction, slot, revalidate, **kw):
        if not flat and owner_sid == grader_sid:
            raise ValueError("same sid")
        assert run_sha256 == room.native_run_sha256
        revalidate()
        @contextmanager
        def read(_):
            yield roles.get((direction,slot))
            revalidate()
        yield NS(read=read)

    def verify(scope, **kw):
        assert scope == sc and kw["observed_grader"] == process and kw["ready"] == ready
        assert kw["start"] == start and kw["grant"] == grant
        kw["revalidate"]()
        return proto.VerifiedOperatorStart(scope,sha256(roles[("owner","challenge")]).hexdigest(),
                                           sha256(start).hexdigest(),sha256(ready).hexdigest())

    def switch(**kw):
        assert kw["expected_paused"] and not kw["paused"]
        kw["revalidate_owner"]()
        transitions.append("StartCAS")
        finished.append(True)

    monkeypatch.setattr(op.time,"time",lambda:150)
    monkeypatch.setattr(op,"installed_local_grader_sid",lambda **kw:grader_sid)
    if flat:
        def no_lookup(**kw): raise AssertionError("must not query separate account")
        monkeypatch.setattr(op,"installed_local_grader_sid",no_lookup)
        monkeypatch.setattr(op,"hold_operator_slot",hold)
        @contextmanager
        def actual_process(expected,**kw):
            assert kw["owner_local"] is True and expected == process
            yield lambda:None
        monkeypatch.setattr(op,"hold_grader_process",actual_process)
    else:
        monkeypatch.setattr(op,"hold_directional_slot",hold)
    monkeypatch.setattr(op,"verify_operator_start",verify)
    monkeypatch.setattr(op,"read_owner_training_started",lambda **kw:bool(finished))
    monkeypatch.setattr(op,"_prove_owner_receipt_destinations",lambda *a:None)
    monkeypatch.setattr(op,"set_owner_training_paused",switch)
    monkeypatch.setattr(op,"_owned_bytes",lambda *a:paused)
    monkeypatch.setattr(r,"_owner_training_launch",lambda *a, **kw:launch)
    roles.pop(("grader","ready"))
    assert op.observe_incumbent_signed_start(chrome,room,launch,loaded,allow_start=True) is None
    assert transitions == []
    roles[("grader","ready")] = ready
    if flat:
        @contextmanager
        def not_live(*a,**kw):
            raise ValueError("native process missing")
            yield
        with monkeypatch.context() as absent:
            absent.setattr(op,"hold_grader_process",not_live)
            with pytest.raises(ValueError,match="native process missing"):
                op.observe_incumbent_signed_start(chrome,room,launch,loaded,allow_start=True)
        assert transitions == []
    else:
        with monkeypatch.context() as same:
            same.setattr(op,"installed_local_grader_sid",lambda **kw:owner_sid)
            with pytest.raises(ValueError):
                op.observe_incumbent_signed_start(chrome,room,launch,loaded,allow_start=True)
        assert transitions == []
        checked = []
        def drift(*, require_standard=False):
            if require_standard:
                checked.append(True)
                if len(checked) > 1:
                    raise ValueError("grade Standard membership changed")
            return grader_sid
        with monkeypatch.context() as changed:
            changed.setattr(op,"installed_local_grader_sid",drift)
            with pytest.raises(ValueError,match="membership changed"):
                op.observe_incumbent_signed_start(chrome,room,launch,loaded,allow_start=True)
        assert transitions == []
    observed = op.observe_incumbent_signed_start(chrome,room,launch,loaded,allow_start=True)
    assert observed == op.observe_incumbent_signed_start(chrome,room,launch,loaded,allow_start=True)
    assert transitions == ["StartCAS"]


@pytest.mark.parametrize("decision",["missing","forged","valid"])
@pytest.mark.parametrize("flat",[False,True])
def test_actual_grader_actor_ready_and_exact_two_responses(monkeypatch, tmp_path, decision, flat):
    import base64
    from contextlib import contextmanager
    from types import SimpleNamespace as NS
    from ai_commerce.hostops_v3 import security
    from ai_commerce.remote import chrome_acquisition
    from ai_commerce.learning import training_operator_grader as actor, training_operator_protocol as proto

    owner_sid, grader_sid = "S-1-5-21-1000","S-1-5-21-1001"
    mode = admission.OWNER_LOCAL_TRUE_FLAT if flat else admission.ISOLATED_ACCOUNT
    if flat: grader_sid = owner_sid
    session = 1 if flat else 2
    launch = admission.TrainingLaunchBinding("a"*40,"12345678-1234-1234-1234-123456789abc",
                                               owner_sid,None,1,"b"*64,TrainingOwnerRoomIdentity("c"*64,"d"*64))
    grant = b"test-pinned-grant"
    scope = proto.OperatorChallenge(launch,"c"*64,"e"*64,"f"*64,("1"*64,"2"*64),
                                    sha256(grant).hexdigest(),grader_sid,"3"*64,100,200,mode)
    process = proto.GraderProcess(grader_sid,session,42,123,"4"*64,False)
    authority = TrainingGradeAuthority("training-grader-hostops-01",tmp_path/"g","5"*64,tmp_path/"k","6"*64)
    owner = admission.TrainingOwnerEnrollment("training-owner-human",tmp_path/"o","a"*64,
              authority.ssh_keygen,authority.ssh_keygen_sha256,authority.principal,authority.allowed_signers_sha256,mode)
    config = tmp_path/"AI-Commerce"/"WakeHub"/"runtime-config.json"
    profile = config.parent/"training-v2-operator"/"grader-public-test" if flat else tmp_path/"AI-Commerce"/"TrainingGrader"
    challenge = canonical(proto.challenge_body(scope,150))
    expected_ready = canonical({"body":proto.ready_body(scope,process,owner_session=1,
                              principal=authority.principal,now=150),"signature_b64":"fixture-not-real"})
    expected_start = canonical({"body":proto.start_body(scope,ready=expected_ready,principal=owner.owner_principal,
                               now=150),"signature_b64":"owner-fixture-not-real"})
    keys = {("owner","challenge"):challenge,("owner","admission"):grant}
    rounds = (("7"*64,"8"*64,"9"*64,b"oracle1"),("0"*64,"a"*64,"b"*64,b"oracle2"))
    arms = (b"actual mocked original A",b"actual mocked original B")
    for i,(round_id,case,rubric,_) in enumerate(rounds,1):
        keys[("owner",f"request-{i}")] = canonical({
            "schema":"TrainingOperatorGradeRequest.v1","challenge_sha256":sha256(challenge).hexdigest(),
            "index":i,"manifest_sha256":scope.manifests[i-1],"binding":{"round_id":round_id,
            "case_sha256":case,"rubric_sha256":rubric},"not_before":110,
            "arms_b64":[base64.b64encode(arm).decode("ascii") for arm in arms],
        })
    if decision != "missing":
        keys[("owner","start")] = expected_start if decision == "valid" else b"forged"
    events, scored, reads = [], [], []
    @contextmanager
    def hold(*, direction, slot, revalidate, **kw):
        key = (direction,slot)
        revalidate()
        @contextmanager
        def read(_):
            reads.append(slot)
            yield keys.get(key)
        def publish(content):
            assert key not in keys
            keys[key] = content
            events.append((slot,json_load(content)["body"]))
        yield NS(read=read,publish_new=publish)

    def json_load(data):
        import json
        return json.loads(data)

    def prepare(**kw):
        assert kw["ordered_arms"] == arms and kw["expected_owner_room"] == launch.owner_room
        scored.append(kw["oracle_raw"])
        return canonical({"schema":"synthetic grade", "index":len(scored)})

    def sign(body, *, before, namespace, **kw):
        before()
        assert namespace == (proto._READY if not scored else actor.ROOM_GRADE_NAMESPACE)
        return canonical({"body":body,"signature_b64":"fixture-not-real"})

    monkeypatch.setattr(actor,"os",NS(name="nt",getpid=lambda:42))
    monkeypatch.setattr(chrome_acquisition,"_enrollment_operator",lambda **kw:(tmp_path,session,grader_sid))
    monkeypatch.setattr(chrome_acquisition,"_current_process_session",lambda:session)
    monkeypatch.setattr(security,"windows_identity",lambda:(grader_sid,False))
    monkeypatch.setattr(actor,"installed_local_grader_sid",lambda **kw:grader_sid)
    if flat:
        monkeypatch.setattr(actor,"hold_operator_slot",hold)
        def no_lookup(**kw): raise AssertionError("must not query separate account")
        monkeypatch.setattr(actor,"installed_local_grader_sid",no_lookup)
    else:
        monkeypatch.setattr(actor,"hold_directional_slot",hold)
    monkeypatch.setattr(actor,"prepare_operator_grade_body",prepare)
    monkeypatch.setattr(actor,"_signed_once",sign)
    monkeypatch.setattr(actor,"_verify_grader",lambda *a:None)
    def verify(sc, **kwargs):
        assert sc == scope and kwargs["ready"] == expected_ready and kwargs["grant"] == grant
        assert kwargs["owner"] == owner and kwargs["observed_grader"] == process
        if kwargs["start"] != expected_start:
            raise ValueError("not independently signed")
        return proto.VerifiedOperatorStart(scope,sha256(challenge).hexdigest(),
                                           sha256(expected_start).hexdigest(),sha256(expected_ready).hexdigest())
    monkeypatch.setattr(actor,"verify_operator_start",verify)
    if decision == "missing":
        def halt(_):
            raise ValueError("simulated deadline")
        monkeypatch.setattr(actor,"time",NS(monotonic=lambda:0,sleep=halt))
    args = dict(scope=scope,process=process,owner_session=1,owner=owner,grader=authority,pinned_rounds=rounds,
                public=profile/"training-grader.pub",private_directory=profile,revalidate=lambda:None,now=lambda:150,config=config,repository_root=tmp_path)
    if decision != "valid":
        with pytest.raises(ValueError,match="simulated deadline|not independently signed"):
            actor.run_attended_grader(**args)
        assert [item[0] for item in events] == ["ready"]
        assert not scored and not any(x.startswith("request-") for x in reads)
        return
    actor.run_attended_grader(**args)
    assert [item[0] for item in events] == ["ready","response-1","response-2"]
    assert scored == [b"oracle1",b"oracle2"]
    assert events[0][1]["process"]["sid"] == grader_sid
    with pytest.raises(ValueError):
        actor.run_attended_grader(**args)
    assert len(events) == 3 and len(scored) == 2


def test_grader_enrollment_accepts_only_held_exact_public_material(monkeypatch, tmp_path):
    from base64 import b64encode
    from contextlib import contextmanager, nullcontext
    from ai_commerce.learning import training_operator_grader_role as role
    from ai_commerce.learning import training_operator_protocol as proto, training_objective_grader as objective

    owner_sid, grader_sid = "S-1-5-21-1000","S-1-5-21-1001"
    bootstrap = dict(source_sha="a"*40,source_digest="b"*64)
    launch = admission.TrainingLaunchBinding(bootstrap["source_sha"],"12345678-1234-1234-1234-123456789abc",
                                               owner_sid,None,1,"c"*64,TrainingOwnerRoomIdentity("d"*64,"e"*64))
    grant = b"test-separately-signed"
    scope = proto.OperatorChallenge(launch,"d"*64,"f"*64,"0"*64,("1"*64,"2"*64),
                                    sha256(grant).hexdigest(),grader_sid,"3"*64,100,200)
    owner_pub, grader_pub = b"training-owner-human ssh-ed25519 synthetic-owner\n", b"training-grader-hostops-01 ssh-ed25519 synthetic-grader\n"
    oracles, rounds = [], []
    for i,(r,c) in enumerate((("4"*64,"5"*64),("6"*64,"7"*64))):
        raw = canonical({"schema":objective.ORACLE_SCHEMA,"case_sha256":c,
                         "rules":{k:{"allowed":["supports"],"critical":[],
                                     "tiers":[{"tokens":["supports"],"points":v}]} for k,v in objective._WEIGHTS}})
        oracles.append(raw)
        rounds.append({"manifest":scope.manifests[i],"round_id":r,"case_sha256":c,"rubric_sha256":sha256(raw).hexdigest()})
    profile = {"schema":"TrainingGraderEnrollment.v1",**bootstrap,"owner_sid":owner_sid,"grader_sid":grader_sid,
               "owner_session":1,"run_sha256":scope.run_sha256,"owner_principal":"training-owner-human",
               "owner_policy_sha256":sha256(owner_pub).hexdigest(),"grader_policy_sha256":sha256(grader_pub).hexdigest(),
               "verifier_sha256":"8"*64,"rounds":rounds}
    bundle = {"schema":"TrainingPublicGraderEnrollment.v1","profile":profile,
              "public_policies":[b64encode(k).decode("ascii") for k in (owner_pub,grader_pub)],
              "oracles":[b64encode(x).decode("ascii") for x in oracles]}
    stores = {"enrollment":canonical(bundle),"challenge":canonical(proto.challenge_body(scope,150)),"admission":grant}
    called = []

    @contextmanager
    def hold(*, run_sha256, owner_sid, grader_sid, direction, slot, revalidate):
        assert run_sha256 is None and direction == "owner" and owner_sid != grader_sid
        class S:
            @contextmanager
            def read(self,limit):
                assert len(stores[slot]) <= limit
                yield stores[slot]
        yield S()

    def verify(actual, opened_owner, bound, manifests, grader, **kw):
        assert actual == grant and bound == launch and manifests == scope.manifests
        assert opened_owner.public_signer.read_bytes() == owner_pub and grader.allowed_signers.read_bytes() == grader_pub
        called.append(True)

    monkeypatch.setattr(role,"hold_directional_slot",hold)
    monkeypatch.setattr(role,"_windows_system_directory",lambda:tmp_path)
    monkeypatch.setattr(role,"windows_training_verifier_custody",lambda *a:nullcontext())
    monkeypatch.setattr(role,"verify_training_admission",verify)
    monkeypatch.setattr(role.time,"time",lambda:150)
    args = dict(bootstrap=bootstrap,owner_sid=owner_sid,grader_sid=grader_sid,root=tmp_path,guard=lambda:None)
    records = role._read_owner_enrollment(**args)
    assert [n for n,_ in records] == ["owner.allowed_signers","grader.allowed_signers","training-grader.pub",
                                      "oracle-1.json","oracle-2.json","enrollment.json"]
    assert records[2][1] == b"ssh-ed25519 synthetic-grader\n" and records[-1][1] == canonical(profile)
    bundle["oracles"][1] = bundle["oracles"][0]
    stores["enrollment"] = canonical(bundle)
    with pytest.raises(ValueError):
        role._read_owner_enrollment(**args)
    assert called == [True]


def test_owner_private_receipt_destinations_only_exact_two_frozen_rounds(monkeypatch,tmp_path):
    from contextlib import contextmanager
    from types import SimpleNamespace as NS
    from ai_commerce.learning import training_operator_owner as op
    from ai_commerce.remote import chrome_acquisition

    sid = "S-1-5-21-1000"
    config = tmp_path/"runtime-config.json"
    first, second = "1"*64, "2"*64
    loaded = NS(plan=NS(offers=tuple(NS(turn=NS(round_id=x)) for x in (first,second))))
    launch = NS(windows_sid=sid)
    made, pinned = [], []

    def make(path, owner, guard):
        assert owner == sid
        guard()
        path.mkdir()
        made.append(path)

    @contextmanager
    def hold(path, root):
        assert path.parent.is_dir() and path.name == op._RECEIPT
        pinned.append(path.parent)
        yield sid,None

    monkeypatch.setattr(chrome_acquisition,"_create_wakehub_private_directory",make)
    monkeypatch.setattr(op.runner,"_private_access",hold)
    op._prepare_owner_receipt_directories(config,launch,loaded,lambda:None)
    folder = tmp_path/op._HANDOFF
    assert made == [folder,folder/first,folder/second]
    assert pinned == made[1:]
    with pytest.raises(ValueError,match="ALREADY_PRESENT"):
        op._prepare_owner_receipt_directories(config,launch,loaded,lambda:None)
    assert made == [folder,folder/first,folder/second]


def test_fixed_windows_sam_alias_is_not_the_ssh_principal(monkeypatch):
    import ctypes
    from types import SimpleNamespace as NS
    from ai_commerce.learning import training_operator_native as native, training_operator_protocol as proto

    local, ssh = "ht-grader-01", "training-grader-hostops-01"
    owner_sid, grader_sid = "S-1-5-21-1000","S-1-5-21-1001"
    assert native.WINDOWS_GRADER_ACCOUNT_ALIAS == local
    assert len(local) <= native._WINDOWS_SAM_MAX == 20 < len(ssh)
    lookups = []

    class Call:
        def __init__(self, fn):
            self.fn = fn
        def __call__(self, *args):
            return self.fn(*args)

    def computer(out, n):
        out.value, n._obj.value = "BOX", 3
        return 1

    def lookup(system, account, sid, count, domain, domain_size, use):
        lookups.append(("sam",system,account))
        domain.value, use._obj.value = "BOX", 1
        return 1

    def admins(_name, out):
        out._obj.value = 1
        return 1

    def group(_system, _sid, name, name_n, domain, domain_n, use):
        name.value = "Administrators"
        return 1

    def members(system, account, level, flags, raw, maximum, entries, total):
        lookups.append(("groups",system,account))
        assert level == 0 and flags == 1
        return 0

    def sid_string(_sid, output):
        output._obj.value = grader_sid
        return 1

    libs = {
        "kernel32":NS(GetComputerNameW=Call(computer),LocalFree=Call(lambda *a:0)),
        "advapi32":NS(LookupAccountNameW=Call(lookup),ConvertStringSidToSidW=Call(admins),
                       LookupAccountSidW=Call(group),ConvertSidToStringSidW=Call(sid_string)),
        "netapi32":NS(NetUserGetLocalGroups=Call(members),NetApiBufferFree=Call(lambda *a:0)),
    }
    monkeypatch.setattr(native,"os",NS(name="nt"))
    monkeypatch.setattr(ctypes,"WinDLL",lambda name,**kw:libs[name],raising=False)
    assert native.installed_local_grader_sid(require_standard=True) == grader_sid
    assert lookups == [("sam",None,"BOX\\"+local),("groups",None,local)]

    launch = admission.TrainingLaunchBinding("a"*40,"12345678-1234-1234-1234-123456789abc",
                                             owner_sid,None,1,"b"*64,TrainingOwnerRoomIdentity("c"*64,"d"*64))
    scope = proto.OperatorChallenge(launch,"c"*64,"e"*64,"f"*64,("1"*64,"2"*64),
                                    "3"*64,grader_sid,"4"*64,100,200)
    process = proto.GraderProcess(grader_sid,2,100,200,"5"*64,False)
    assert proto.ready_body(scope,process,owner_session=1,principal=ssh,now=150)["grader_principal"] == ssh
    with pytest.raises(ValueError):
        proto.ready_body(scope,process,owner_session=1,principal=local,now=150)

    # Using the logical SSH name as a native alias is rejected before either Win32 API.
    monkeypatch.setattr(native,"WINDOWS_GRADER_ACCOUNT_ALIAS",ssh)
    with pytest.raises(ValueError):
        native.installed_local_grader_sid(require_standard=True)
    assert len(lookups) == 2


def test_all_native_pilot_paths_use_official_programdata_known_folder(monkeypatch):
    from types import SimpleNamespace as NS
    from ai_commerce.learning import training_operator_exchange as exchange
    from ai_commerce.remote import chrome_acquisition

    owner, grader = "S-1-5-21-1000", "S-1-5-21-1001"
    expected = "62AB5D82-FDC1-4DC3-A9DD-070D1D495D97"
    calls = []

    def known_folder(value):
        calls.append(value)
        raise ValueError("synthetic native resolver stop")

    def guard():
        pass

    monkeypatch.setattr(exchange,"os",NS(name="nt"))
    monkeypatch.setattr(chrome_acquisition,"_native_known_folder",known_folder)
    with monkeypatch.context() as owner_actor:
        owner_actor.setattr(exchange,"windows_identity",lambda:(owner,False))
        with pytest.raises(ValueError,match="synthetic native resolver stop"):
            with exchange.hold_directional_slot(run_sha256="1"*64,owner_sid=owner,grader_sid=grader,
                                                direction="owner",slot="challenge",revalidate=guard):
                pytest.fail("no path fallback is allowed")
    with monkeypatch.context() as grader_actor:
        grader_actor.setattr(exchange,"windows_identity",lambda:(grader,False))
        with pytest.raises(ValueError,match="synthetic native resolver stop"):
            with exchange.hold_directional_slot(run_sha256=None,owner_sid=owner,grader_sid=grader,
                                                direction="owner",slot="enrollment",revalidate=guard):
                pytest.fail("no path fallback is allowed")
        with pytest.raises(ValueError,match="synthetic native resolver stop"):
            exchange.registered_owner_peer(grader)
    with monkeypatch.context() as installer:
        installer.setattr(exchange,"windows_identity",lambda:(owner,True))
        with pytest.raises(ValueError,match="synthetic native resolver stop"):
            exchange.provision_fixed_pilot_directories(owner_sid=owner,grader_sid=grader,
                release_files={"ai_commerce/synthetic.py":b"# test"},release_pin=b"synthetic",revalidate=guard)
    assert calls == [expected] * 4
