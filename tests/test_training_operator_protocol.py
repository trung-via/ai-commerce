from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
import pytest

from ai_commerce.hostops_v3.contract import canonical
from ai_commerce.learning import training_operator_protocol as p
from ai_commerce.learning.training_admission import TrainingLaunchBinding, TrainingOwnerEnrollment
from ai_commerce.learning.training_grade import TrainingGradeAuthority

OWNER = "S-1-5-21-1-2-3-1000"
GRADER = "S-1-5-21-1-2-3-1001"


def setup(monkeypatch):
    exe = Path("ssh-keygen")
    grant = b"externally validated synthetic admission"
    launch = TrainingLaunchBinding("a"*40, "12345678-1234-1234-1234-123456789abc", OWNER,
                                   "literal-native-account", 9, "b"*64)
    owner = TrainingOwnerEnrollment("training-owner-human", Path("owner"), "c"*64, exe, "d"*64,
                                   "training-grader-hostops-01", "e"*64)
    grader = TrainingGradeAuthority("training-grader-hostops-01", Path("grader"), "e"*64, exe, "d"*64)
    scope = p.OperatorChallenge(launch, "f"*64, "0"*64, "1"*64, ("2"*64, "3"*64),
                                p.digest(grant), GRADER, "4"*64, 100, 200)
    process = p.GraderProcess(GRADER, 2, 125, 400, "5"*64, False)
    called = []
    monkeypatch.setattr(p, "windows_training_verifier_custody", lambda path, sha: nullcontext(path))
    monkeypatch.setattr(p, "verify_training_admission", lambda raw, *a, **kw: called.append(("admission", raw)))
    monkeypatch.setattr(p, "_pinned_file", lambda path, sha, bound: path.name.encode())
    def verify(body, signature, signers, principal, namespace, executable):
        assert (signature, principal, namespace, signers.read_bytes()) in (
            ("R", grader.principal, p._READY, b"grader"), ("S", owner.owner_principal, p._START, b"owner"),
        )
        called.append((signature, namespace))
    monkeypatch.setattr(p, "verify_signature", verify)
    ready = canonical({"body": p.ready_body(scope, process, owner_session=1,
                                            principal=grader.principal, now=150), "signature_b64":"R"})
    start = canonical({"body": p.start_body(scope, ready=ready, principal=owner.owner_principal,
                                            now=150), "signature_b64":"S"})
    return scope, dict(grant=grant, ready=ready, start=start, owner=owner, grader=grader,
                       observed_grader=process, owner_session=1, revalidate=lambda:None,
                       now=lambda:150), called


def test_two_distinct_domains_and_admission(monkeypatch):
    scope, params, called = setup(monkeypatch)
    assert p.verify_operator_start(scope, **params) == p.VerifiedOperatorStart(
        scope, p.digest(canonical(p.challenge_body(scope, 150))),
        p.digest(params["start"]), p.digest(params["ready"]))
    assert [name for name, _ in called] == ["admission", "R", "S", "admission"]


@pytest.mark.parametrize("field", ["run_sha256", "plan_sha256", "paused_sha256", "nonce"])
def test_changed_context_rejects_even_with_old_signatures(monkeypatch, field):
    scope, params, _ = setup(monkeypatch)
    changed = replace(scope, **{field:"9"*64})
    with pytest.raises(ValueError, match="TRAINING_OPERATOR_HANDOFF_UNVERIFIED"):
        p.verify_operator_start(changed, **params)


@pytest.mark.parametrize("which", ["grant","ready","start","session","process","same_sid","elevated","expired"])
def test_changed_proof_or_wrong_native_context_rejects(monkeypatch, which):
    scope, prm, _ = setup(monkeypatch)
    if which == "grant":
        prm["grant"] = b"other"
    elif which == "ready":
        prm["ready"] = prm["start"]
    elif which == "start":
        prm["start"] = prm["ready"]
    elif which == "session":
        prm["owner_session"] = prm["observed_grader"].session
    elif which == "process":
        prm["observed_grader"] = replace(prm["observed_grader"], pid=126)
    elif which == "same_sid":
        scope = replace(scope, grader_sid=OWNER)
    elif which == "elevated":
        prm["observed_grader"] = replace(prm["observed_grader"], elevated=True)
    else:
        prm["now"] = lambda:scope.expires_at
    with pytest.raises(ValueError, match="TRAINING_OPERATOR_HANDOFF_UNVERIFIED"):
        p.verify_operator_start(scope, **prm)


@pytest.mark.parametrize("directory",[True, False])
def test_directional_read_only_peer_never_gets_ambient_or_delete_right(directory):
    from ai_commerce.learning.training_operator_native import directional_acl
    mask = 0x1200a9 if directory else 0x120089
    exact = ((0,0,0x1f01ff,GRADER),(0,0,mask,OWNER))
    directional_acl(GRADER,True,exact,writer=GRADER,reader=OWNER,directory=directory)
    for subject, protected, entries in (
        (OWNER,True,exact), (GRADER,False,exact),
        (GRADER,True,exact + ((0,0,mask,"S-1-1-0"),)),
        (GRADER,True,(exact[0],(0,0x10,mask,OWNER))),
        (GRADER,True,(exact[0],(0,0,mask | 0x40,OWNER))),
        (GRADER,True,(exact[0],(0,0,mask | 0x40000,OWNER))),
    ):
        with pytest.raises(ValueError, match="TRAINING_OPERATOR_HANDOFF_UNVERIFIED"):
            directional_acl(subject,protected,entries,writer=GRADER,reader=OWNER,directory=directory)


def test_directional_ephemeral_slot_never_lets_peer_publish(monkeypatch, tmp_path):
    from ai_commerce.learning import training_operator_exchange as exchange
    promotions = []
    monkeypatch.setattr(exchange, "_new_stage", lambda *a, **k: promotions.append(a))
    name = tmp_path / "ready.json"
    peer = exchange._DirectionalSlot(name, GRADER, OWNER, (OWNER, False), lambda: None)
    with pytest.raises(ValueError, match="TRAINING_OPERATOR_HANDOFF_UNVERIFIED"):
        peer.publish_new(b"fixture")
    assert not promotions and not name.exists()


@pytest.mark.parametrize("existing", ["ready.json", "ready.json.stale.part"])
def test_directional_slot_refuses_overwrite_or_prior_stage(monkeypatch, tmp_path, existing):
    from ai_commerce.learning import training_operator_exchange as exchange
    promotions = []
    monkeypatch.setattr(exchange, "_new_stage", lambda *a, **k: promotions.append(a))
    item = tmp_path / existing
    item.write_bytes(b"prior")
    writer = exchange._DirectionalSlot(tmp_path / "ready.json", GRADER, OWNER, (GRADER, False), lambda:None)
    with pytest.raises(ValueError, match="TRAINING_OPERATOR_HANDOFF_UNVERIFIED"):
        writer.publish_new(b"replacement")
    assert not promotions and item.read_bytes() == b"prior"


def test_owner_bootstrap_refuses_nonwindows_without_loading_owner_runtime(monkeypatch, capsys):
    import importlib.util
    import sys
    source = Path(__file__).resolve().parents[1] / "src/ai_commerce/wakehub_runtime/training_owner_bootstrap.py"
    spec = importlib.util.spec_from_file_location("test_training_owner_bootstrap", source)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "os", type("LocalOnly", (), {"name": "posix"})())
    monkeypatch.setattr(sys, "argv", ["training_owner_bootstrap.py", "submit-training-start"])
    assert script.main() == 2
    assert '"TRAINING_ATTENDED_OWNER_COMMAND_UNVERIFIED"' in capsys.readouterr().out


@pytest.mark.parametrize("literal", [None, "different-account", "literal-native-account"])
def test_incumbent_observer_requires_exact_real_literal_and_uses_only_journal_ref(monkeypatch, tmp_path, literal):
    from types import SimpleNamespace
    from ai_commerce.learning import training_operator_owner as op
    from ai_commerce.wakehub_runtime import runner

    scope, _, _ = setup(monkeypatch)
    proof = []
    dot = runner.cdp_doorbell._OWNER_DOT_URL_SHA256
    chrome = object.__new__(runner._SupervisorChrome)
    observer = object.__new__(runner.LocalChromeDoorbellAdapter)
    object.__setattr__(observer, "allow_submit", False)
    registration = SimpleNamespace(binding=scope.launch)
    # replace(binding, chat_url=...) needs an actual dataclass binding.
    from dataclasses import dataclass
    @dataclass(frozen=True)
    class Binding:
        chat_url: str
    registration.binding = Binding("prior")
    browser = ("x", "x", "x", "x", 1000, "role")
    lifecycle = ("OWNED", 1, False)
    chrome.runtime = SimpleNamespace(registration=registration)
    chrome.sender = SimpleNamespace(project_context=("owner", "desktop"), adapter=observer,
        _owner_snapshot=lambda: ("OWNED", browser), _matches_owner=lambda *a: True,
        _same_lifecycle=lambda x,y: x == y)
    chrome._operational_custody = lambda: None
    chrome._operational_run_sha256 = "f" * 64
    chrome.hostops = False
    chrome.stop = lambda: False
    monkeypatch.setattr(runner._SupervisorChrome, "_lifecycle_snapshot", lambda _ : lifecycle)
    monkeypatch.setattr(runner, "_CODE_ROOT", tmp_path)
    monkeypatch.setattr(runner.cdp_doorbell, "_validate_dot_target_url", lambda *a, **k: dot)
    monkeypatch.setattr(runner, "_owner_training_launch", lambda *a: scope.launch)
    monkeypatch.setattr(runner, "_owned_chrome_process", lambda *a: (1000, 100))
    monkeypatch.setattr(runner, "_check_project_browser_generation", lambda *a, **k: 100)
    monkeypatch.setattr(runner, "_same_project_browser", lambda x,y: x == y)
    monkeypatch.setattr(runner, "_a03_owner_room_journal_anchor",
                        lambda runtime: SimpleNamespace(target_sha256=dot, owner_user_ref="exact-journal-user"))
    def observe(_self, *, binding, owner_user_ref, revalidate):
        revalidate()
        proof.append((binding.chat_url, owner_user_ref))
        return literal, "READY"
    monkeypatch.setattr(runner.LocalChromeDoorbellAdapter, "observe_open_dot_owner_account", observe)
    if literal == scope.launch.account_id:
        assert op.observe_incumbent_training_account(chrome, repository_root=tmp_path, dot_url="live-dot") == literal
    else:
        with pytest.raises(ValueError, match="TRAINING_OPERATOR_HANDOFF_UNVERIFIED"):
            op.observe_incumbent_training_account(chrome, repository_root=tmp_path, dot_url="live-dot")
    assert proof == [("live-dot", "exact-journal-user")]


def test_grader_request_only_accepts_exact_challenge_round_and_pins():
    from base64 import b64encode
    from ai_commerce.learning.training_operator_grader import _decode_request
    raw = {"schema":"TrainingOperatorGradeRequest.v1", "challenge_sha256":"a"*64, "index":1,
           "manifest_sha256":"b"*64, "binding":{"case_sha256":"c"*64, "rubric_sha256":"d"*64,
                                                "round_id":"e"*64},
           "arms_b64":[b64encode(x).decode() for x in (b"arm-a",b"arm-b")], "not_before":100}
    expected = dict(challenge_commitment="a"*64,index=1,manifest="b"*64,case="c"*64,
                    rubric="d"*64,round_id="e"*64)
    assert _decode_request(canonical(raw),**expected) == (
        canonical(raw["binding"]), (b"arm-a",b"arm-b"), 100)
    for changed in (dict(raw,index=True), dict(raw,index=2), dict(raw,manifest_sha256="f"*64),
                    dict(raw,challenge_sha256="f"*64), dict(raw,arms_b64=["junk%%%%","ok=="])):
        with pytest.raises(ValueError):
            _decode_request(canonical(changed),**expected)


def test_owner_local_mode_commits_same_account_without_legacy_downgrade(monkeypatch):
    from ai_commerce.learning.training_admission import OWNER_LOCAL_TRUE_FLAT
    from ai_commerce.learning.training_identity import TrainingOwnerRoomIdentity
    scope, params, called = setup(monkeypatch)
    launch = replace(scope.launch,account_id=None,owner_room=TrainingOwnerRoomIdentity(scope.run_sha256,"8"*64))
    flat = replace(scope,launch=launch,grader_sid=OWNER,trust_mode=OWNER_LOCAL_TRUE_FLAT)
    process = replace(params["observed_grader"],sid=OWNER,session=1)
    grant = params["grant"]
    proof = p.challenge_body(flat,150)
    assert proof["schema"] == "TrainingRoomOperatorChallenge.v2" and proof["trust_mode"] == OWNER_LOCAL_TRUE_FLAT
    ready = canonical({"body":p.ready_body(flat,process,owner_session=1,principal=params["grader"].principal,now=150),
                       "signature_b64":"R"})
    start = canonical({"body":p.start_body(flat,ready=ready,principal=params["owner"].owner_principal,now=150),
                       "signature_b64":"S"})
    local = dict(params, ready=ready,start=start,observed_grader=process,
                 owner=replace(params["owner"],trust_mode=OWNER_LOCAL_TRUE_FLAT))
    assert p.verify_operator_start(flat,**local).challenge_sha256 == p.digest(canonical(proof))
    for invalid in (dict(local,owner=params["owner"]),dict(local,ready=params["ready"]),
                    dict(local,observed_grader=replace(process,session=2)),
                    dict(local,observed_grader=replace(process,pid=process.pid+1))):
        with pytest.raises(ValueError):
            p.verify_operator_start(flat,**invalid)
    with pytest.raises(ValueError):
        p.challenge_body(replace(flat,trust_mode="ISOLATED_ACCOUNT"),150)
    with pytest.raises(ValueError):
        p.challenge_body(replace(flat,grader_sid=GRADER),150)


def test_owner_local_slot_never_replaces_prior_response(monkeypatch,tmp_path):
    from ai_commerce.learning import training_operator_exchange as e
    proof=[]
    slot=e._OwnerLocalSlot(tmp_path/"response-2.json",OWNER,(OWNER,False),lambda:None,may_publish=True)
    reader=e._OwnerLocalSlot(tmp_path/"response-2.json",OWNER,(OWNER,False),lambda:None,may_publish=False)
    with pytest.raises(ValueError):
        reader.publish_new(b"new")
    monkeypatch.setattr(slot,"_stage_handle",lambda *a:proof.append(a))
    (tmp_path/"response-2.json").write_bytes(b"prior")
    with pytest.raises(ValueError):
        slot.publish_new(b"new")
    assert not proof and (tmp_path/"response-2.json").read_bytes()==b"prior"
