"""D5 Chrome Acquisition: synthetic and read-only checks; never launch Chrome."""
from contextlib import nullcontext
from pathlib import Path, PureWindowsPath
import hashlib
import json
import re
import os
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from ai_commerce.remote import chrome_acquisition as ca


def test_windows_tcp_table_keeps_both_families_and_filters_only_port():
    def tcp4(address, port, pid):
        return struct.pack("<I4sIIII", 2, socket.inet_aton(address), socket.htons(port), 0, 0, pid)

    tcp6 = struct.pack("<16sII16sIIII", socket.inet_pton(socket.AF_INET6, "::"), 0,
                       socket.htons(9444), bytes(16), 0, 0, 2, 999)
    rows4 = struct.pack("<I", 2) + tcp4("127.0.0.1", 9444, 123) + tcp4("0.0.0.0", 9333, 456)
    rows6 = struct.pack("<I", 1) + tcp6
    assert ca._tcp_listener_rows(rows4, socket.AF_INET, 9444) == [
        {"LocalAddress": "127.0.0.1", "LocalPort": 9444, "OwningProcess": 123},
    ]
    assert ca._tcp_listener_rows(rows6, socket.AF_INET6, 9444) == [
        {"LocalAddress": "::", "LocalPort": 9444, "OwningProcess": 999},
    ]
    assert ca._tcp_listener_rows(bytes(4), socket.AF_INET, 9444) == []
    with pytest.raises(ca.AcquisitionBlocked, match="^WINDOWS_PROBE_INVALID$"):
        ca._tcp_listener_rows(rows6[:-1], socket.AF_INET6, 9444)


@pytest.mark.parametrize("demand_claims", [False, True])
def test_windows_inventory_retains_process_rows_and_checks_tcp_stability(monkeypatch, demand_claims):
    listener = {"LocalAddress": "127.0.0.1", "LocalPort": 9444, "OwningProcess": 123}
    processes = [{
        "ProcessId": pid, "ParentProcessId": 123 if pid > 123 else 1, "SessionId": 7,
        "CommandLine": ("chrome.exe -remote-debugging-port=9444" if pid == 125
                        else "chrome.exe --type=renderer"),
        "ExecutablePath": r"C:\example\chrome.exe", "CreationDate": "2026-11-26T01:00:00Z",
    } for pid in range(123, 223)]
    processes[2]["ParentProcessId"] = 124
    query = Mock(return_value=[listener])
    monkeypatch.setattr(ca, "_windows_tcp_listeners", query)
    monkeypatch.setattr(ca, "_powershell", lambda: Path("pwsh.exe"))
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps({"processes": processes}).encode()))
    monkeypatch.setattr(ca.subprocess, "run", run)

    def read_owners(rows):
        for row in rows:
            row["OwnerSid"] = "S-1-5-21-101-202-303-1001"

    read = Mock(side_effect=read_owners)
    monkeypatch.setattr(ca, "_windows_process_owners", read)
    result = ca._query_windows(9444, demand_claims=demand_claims)
    assert result["listeners"] == [listener]
    expected = processes[:3] if demand_claims else processes
    assert result["processes"] == [
        {**row, "OwnerSid": "S-1-5-21-101-202-303-1001"} for row in expected
    ]
    read.assert_called_once_with(result["processes"])
    run.assert_called_once()
    script = run.call_args.args[0][-1]
    assert script.startswith(ca._POWERSHELL_TASK_READ_PREAMBLE)
    assert "Invoke-CimMethod" not in script and "Get-NetTCPConnection" not in script
    assert "-OperationTimeoutSec 3" in script and run.call_args.kwargs["timeout"] == 8

    query.side_effect = [[listener], [listener, {**listener, "LocalAddress": "::"}]]
    with pytest.raises(ca.AcquisitionBlocked, match="^CHROME_OBSERVATION_CHANGED$"):
        ca._query_windows(9444, demand_claims=demand_claims)


def test_project_live_census_attests_the_target_before_unrelated_process_details(monkeypatch, tmp_path):
    # The logon fixture replaces the census with its synthetic inventory.
    query_windows = ca._query_windows
    env, _, _, inventory, _ = logon_fixture(monkeypatch, tmp_path, running=True)
    target, = inventory["processes"]
    target.update(ParentProcessId=1, SessionId=4, CommandLine=json.dumps(env.command() + ["--enable-logging"]))
    unrelated = {"ProcessId": target["ProcessId"] + 1, "CommandLine": json.dumps([
        "chrome.exe", "--user-data-dir=unrelated", "/remote-debugging-port=invalid", "--type=",
    ])}
    raw = {"processes": [target, unrelated]}
    monkeypatch.setattr(ca, "_windows_tcp_listeners", lambda port: inventory["listeners"])
    monkeypatch.setattr(ca, "_powershell", lambda: Path("pwsh.exe"))
    monkeypatch.setattr(ca.subprocess, "run", Mock(return_value=SimpleNamespace(
        returncode=0, stdout=json.dumps(raw).encode())))
    attest = Mock()
    monkeypatch.setattr(ca, "_windows_process_owners", attest)

    observed = query_windows(9444, demand_claims=True, project_profile=env.user_data_dir)
    assert observed["processes"] == [target]
    attest.assert_called_once_with(observed["processes"], include_creation_ticks=True)
    assert ca._observe_9444_inventory(env, observed, session=1, sid=_OPERATOR_SID, project_live=True)[0] == "OWNED"
    with pytest.raises(ca._Lifecycle9444Hold):
        ca._lifecycle_inventory(env, observed, session=1, sid=_OPERATOR_SID, configured_owned=True)


@pytest.mark.parametrize("fault", ["pid", "image", "profile", "bind", "competing-port", "competing-profile",
                                   "malformed", "wrong-owner", "unsafe-switch", "missing-listener"])
def test_project_live_census_rejects_unproven_target(monkeypatch, tmp_path, fault):
    env, _, _, inventory, _ = logon_fixture(monkeypatch, tmp_path, running=True)
    target, = inventory["processes"]
    listener, = inventory["listeners"]
    if fault == "pid":
        listener["OwningProcess"] += 1
    elif fault == "image":
        target["ExecutablePath"] = str(tmp_path / "other.exe")
    elif fault == "profile":
        target["CommandLine"] = json.dumps([arg.replace("--profile-directory=Default", "--profile-directory=Other")
                                           for arg in env.command()])
    elif fault == "bind":
        listener["LocalAddress"] = "0.0.0.0"
    elif fault.startswith("competing-"):
        claim = ("/remote-debugging-port=09444" if fault == "competing-port"
                 else f"-user-data-dir={env.user_data_dir}")
        inventory["processes"].append(dict(target, ProcessId=target["ProcessId"] + 1,
                                           CommandLine=json.dumps([str(env.executable), claim])))
    elif fault == "malformed":
        target["CommandLine"] = None
    elif fault == "wrong-owner":
        target["OwnerSid"] = "S-1-5-18"
    elif fault == "unsafe-switch":
        target["CommandLine"] = json.dumps(env.command() + ["--remote-allow-origins=*"])
    else:
        inventory["listeners"] = []
    with pytest.raises(ca.AcquisitionBlocked):
        ca._observe_9444_inventory(env, inventory, session=1, sid=_OPERATOR_SID, project_live=True)


@pytest.mark.parametrize("case, hold", [
    ("listener", None),
    ("no_listener", None),
    ("missing_ancestor", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("duplicate_ancestor", "PROCESS_IDENTITY_UNKNOWN"),
    ("invalid_parent", "PROCESS_IDENTITY_UNKNOWN"),
    ("invalid_seed", "PROCESS_IDENTITY_UNKNOWN"),
    ("foreign_owner", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("foreign_image", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("foreign_session", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("chronology", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("cycle", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("conflicting_listener", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("conflicting_profile", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("aliased_port", "BROWSER_OWNERSHIP_UNPROVEN"),
])
def test_rebind_inventory_attests_only_selected_claimants(monkeypatch, tmp_path, case, hold):
    config, repo, home, data = fixture(tmp_path)
    data.update(cdp_endpoint="http://127.0.0.1:9444", allow_launch=False)
    env = ca._environment_from_value(data, config, repo, local_app_data=home)
    profile = env.user_data_dir
    shell = tmp_path / "pwsh.exe"
    unrelated = tmp_path / "Unrelated"
    argv_by_line = {}

    def command_line(argv):
        line = subprocess.list2cmdline(argv)
        argv_by_line[line] = argv
        return line

    root = dict(owner(env, pid=100, session=7), ParentProcessId=1,
                CreationDate="2026-11-26T01:00:00Z", CommandLine=command_line(env.command()))
    utility = dict(root, ProcessId=101, ParentProcessId=100, CreationDate="2026-11-26T01:00:01Z",
                   CommandLine=command_line(["chrome.exe", "--type=utility"]))
    renderer = dict(root, ProcessId=102, ParentProcessId=101, CreationDate="2026-11-26T01:00:02Z",
                    CommandLine=command_line(["chrome.exe", "--type=renderer",
                                              "--remote-debugging-port=9444", f"--user-data-dir={profile}"]))
    rows = [root, {"ProcessId": 103, "CommandLine": command_line(
        ["chrome.exe", "--remote-debugging-port=9333", f"--user-data-dir={unrelated}"])},
        utility, renderer, {"ProcessId": 104, "CommandLine": "chrome.exe --type=renderer"}]
    listeners = [{"LocalAddress": "127.0.0.1", "LocalPort": 9444, "OwningProcess": 100}]
    if case == "no_listener":
        listeners.clear()
    elif case == "missing_ancestor":
        rows.remove(utility)
    elif case == "duplicate_ancestor":
        rows[-1].update(utility, ProcessId=104)
        rows.append(dict(utility, ParentProcessId=104))
    elif case == "invalid_parent":
        utility["ParentProcessId"] = []
    elif case == "invalid_seed":
        renderer["ProcessId"] = []
    elif case == "foreign_image":
        image = env.executable.with_name("other.exe")
        image.touch()
        utility["ExecutablePath"] = str(image)
    elif case == "foreign_session":
        utility["SessionId"] = 8
    elif case == "chronology":
        utility["CreationDate"] = root["CreationDate"]
    elif case == "cycle":
        utility["ParentProcessId"] = 102
    elif case == "conflicting_listener":
        listeners[0]["OwningProcess"] = 102
    elif case == "conflicting_profile":
        rows.append(dict(root, ProcessId=105, CommandLine=command_line(
            [str(env.executable), f"--user-data-dir={profile}"])))
    elif case == "aliased_port":
        line = 'chrome.exe /"remote-debugging-port" 9444'
        argv_by_line[line] = ["chrome.exe", "/remote-debugging-port", "9444"]
        rows.append(dict(root, ProcessId=105, CommandLine=line))

    monkeypatch.setattr(ca, "_windows_tcp_listeners", Mock(return_value=listeners))
    monkeypatch.setattr(ca, "_powershell", Mock(side_effect=AssertionError("Rebind reselected the shell")))
    monkeypatch.setattr(ca, "_commandline_argv", argv_by_line.__getitem__)
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps({"processes": rows}).encode()))
    monkeypatch.setattr(ca.subprocess, "run", run)

    def attest_owners(processes):
        for row in processes:
            row["OwnerSid"] = ("S-1-5-21-1-2-3-1002"
                               if case == "foreign_owner" and row["ProcessId"] == 101 else _OPERATOR_SID)

    attest = Mock(side_effect=attest_owners)
    monkeypatch.setattr(ca, "_windows_process_owners", attest)
    if hold == "PROCESS_IDENTITY_UNKNOWN":
        with pytest.raises(ca.AcquisitionBlocked, match=f"^{hold}$"):
            ca._query_windows(9444, rebind_shell=shell, rebind_profile=profile)
        attest.assert_not_called()
        return

    inventory = ca._query_windows(9444, rebind_shell=shell, rebind_profile=profile)
    assert run.call_args.args[0][0] == str(shell)
    with pytest.raises(ca.AcquisitionBlocked, match=f"^{hold}$") if hold else nullcontext():
        state, _ = ca._observe_9444_inventory(
            env, inventory, session=7, sid=_OPERATOR_SID, for_adoption=False, allow_no_listener=True)
        assert state == ("OWNED" if listeners else "NO_LISTENER")
    if hold is None:
        expected = [dict(row, OwnerSid=_OPERATOR_SID) for row in (root, utility, renderer)]
        assert inventory == {"listeners": listeners, "processes": expected}
        attest.assert_called_once_with(expected)


@pytest.mark.parametrize("switch, conflict", [
    ("--disable-background-mode", False),
    ("--remote-debugging-port=9444", True),
    ("-remote-debugging-port=9444", True),
    ('-"remote-debugging-port"=9444', True),
    ("/user-data-dir={profile}", True),
    ("/remote-debugging-port", True),
])
def test_demand_inventory_checks_claims_before_listener(monkeypatch, tmp_path, switch, conflict):
    executable = tmp_path / "chrome.exe"
    env = ca.ChromeEnvironment(executable, tmp_path, "Default", "http://127.0.0.1:9444",
                               9444, True, tmp_path / "chrome.json")
    switch = switch.format(profile=tmp_path)
    process = {
        "ProcessId": 123, "ParentProcessId": 1, "SessionId": 1,
        "CommandLine": f'chrome.exe "{switch}"' if '"' not in switch else f"chrome.exe {switch}",
        "ExecutablePath": str(executable), "CreationDate": "2026-11-26T01:00:00Z",
    }
    tcp = Mock(return_value=[])
    native = Mock(return_value=SimpleNamespace(
        returncode=0, stdout=json.dumps({"processes": [process]}).encode()))
    monkeypatch.setattr(ca, "_windows_tcp_listeners", tcp)
    monkeypatch.setattr(ca, "_powershell", lambda: Path("pwsh.exe"))
    monkeypatch.setattr(ca.subprocess, "run", native)
    monkeypatch.setattr(ca, "_windows_process_owners", Mock())
    monkeypatch.setattr(ca, "_commandline_argv", lambda _: ["chrome.exe", switch.replace('"', '')])

    inventory = ca._query_windows(9444, demand_claims=True)
    assert inventory["processes"] == ([process] if conflict else [])
    native.assert_called_once()
    assert tcp.call_count == 2
    if conflict:
        with pytest.raises(ca.AcquisitionBlocked, match="^BROWSER_OWNERSHIP_UNPROVEN$"):
            ca._observe_9444_inventory(env, inventory, session=1, sid=_OPERATOR_SID)
    else:
        assert ca._observe_9444_inventory(env, inventory, session=1, sid=_OPERATOR_SID) == ("ABSENT", ((), ()))


def test_listener_only_windows_inventory_queries_one_pid_and_keeps_native_creation(monkeypatch):
    listener = {"LocalAddress": "127.0.0.1", "LocalPort": 9444, "OwningProcess": 123}
    process = {
        "ProcessId": 123, "ParentProcessId": 1, "SessionId": 7,
        "CommandLine": "chrome.exe --remote-debugging-port=9444",
        "ExecutablePath": r"C:\example\chrome.exe", "CreationDate": "2026-11-26T01:00:00Z",
    }
    tcp = Mock(return_value=[listener])
    monkeypatch.setattr(ca, "_windows_tcp_listeners", tcp)
    monkeypatch.setattr(ca, "_powershell", lambda: Path("pwsh.exe"))
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps({"processes": [process]}).encode()))
    monkeypatch.setattr(ca.subprocess, "run", run)
    ticks = ca._creation_ticks(process["CreationDate"]) + 4

    def read_owner(rows, *, include_creation_ticks):
        assert include_creation_ticks and rows == [process]
        rows[0].update(OwnerSid=_OPERATOR_SID, CreatedTicks=ticks)

    owner = Mock(side_effect=read_owner)
    monkeypatch.setattr(ca, "_windows_process_owners", owner)
    assert ca._query_windows(9444, listener_only=True) == {
        "listeners": [listener], "processes": [{**process, "OwnerSid": _OPERATOR_SID, "CreatedTicks": ticks}],
    }
    script = run.call_args.args[0][-1]
    assert '-Filter "ProcessId = 123"' in script and "Name = 'chrome.exe'" not in script
    assert tcp.call_count == 2

    tcp.side_effect = [[], [listener]]
    with pytest.raises(ca.AcquisitionBlocked, match="^CHROME_OBSERVATION_CHANGED$"):
        ca._query_windows(9444, listener_only=True)
    run.assert_called_once()
    owner.assert_called_once()


def test_configured_listener_rejects_other_ports_before_inventory(monkeypatch):
    env = SimpleNamespace(port=9333, endpoint="http://127.0.0.1:9333")
    query = Mock()
    monkeypatch.setattr(ca, "_query_windows", query)

    with pytest.raises(ca._Lifecycle9444Hold, match="^CHROME_OWNER_UNPROVEN$"):
        ca._configured_9444_listener(env, session=7, sid=_OPERATOR_SID)
    query.assert_not_called()


def test_configured_listener_reports_foreign_owner_as_private_hold(monkeypatch):
    env = SimpleNamespace(port=9444, endpoint="http://127.0.0.1:9444")
    query = Mock(return_value={
        "listeners": [{"LocalAddress": "127.0.0.1", "LocalPort": 9444, "OwningProcess": 123}],
        "processes": [{"SessionId": 7, "OwnerSid": "S-1-5-21-1-2-3-1002"}],
    })
    monkeypatch.setattr(ca, "_query_windows", query)

    with pytest.raises(ca._Lifecycle9444Hold, match="^FOREIGN_PORT_OWNER$"):
        ca._configured_9444_listener(env, session=7, sid=_OPERATOR_SID)
    query.assert_called_once_with(9444, listener_only=True)


@pytest.mark.parametrize("fault,code", [
    ("tcp", "WINDOWS_PROBE_TCP_FAILED"),
    ("timeout", "WINDOWS_PROBE_TIMEOUT"),
    ("launch", "WINDOWS_PROBE_UNAVAILABLE"),
    ("nonzero", "WINDOWS_PROBE_UNAVAILABLE"),
    ("cim", "WINDOWS_PROBE_CIM_FAILED"),
    ("serialize", "WINDOWS_PROBE_INVALID"),
    ("encoding", "WINDOWS_PROBE_INVALID"),
    ("shape", "WINDOWS_PROBE_INVALID"),
    ("command", "PROCESS_IDENTITY_UNKNOWN"),
    ("creation", "PROCESS_IDENTITY_UNKNOWN"),
    ("owner", "WINDOWS_PROBE_OWNER_FAILED"),
])
def test_windows_inventory_failure_cannot_return_absence(monkeypatch, fault, code):
    row = {
        "ProcessId": 123, "ParentProcessId": 1, "SessionId": 7, "ExecutablePath": "chrome.exe",
        "CommandLine": None if fault == "command" else "chrome.exe",
        "CreationDate": None if fault == "creation" else "2026-11-26T01:00:00Z",
    }
    monkeypatch.setattr(ca, "_powershell", lambda: Path("pwsh.exe"))
    tcp = Mock(return_value=[])
    run = Mock(return_value=SimpleNamespace(
        returncode={"nonzero": 1, "cim": 20, "serialize": 21}.get(fault, 0),
        stdout={"encoding": b"\xff", "shape": b'{"processes":null}'}.get(
            fault, json.dumps({"processes": [row]}).encode()),
    ))
    owners = Mock()
    monkeypatch.setattr(ca, "_windows_tcp_listeners", tcp)
    monkeypatch.setattr(ca.subprocess, "run", run)
    monkeypatch.setattr(ca, "_windows_process_owners", owners)
    if fault == "tcp":
        tcp.side_effect = ca.AcquisitionBlocked(code)
    elif fault == "timeout":
        run.side_effect = subprocess.TimeoutExpired("private command", 8)
    elif fault == "launch":
        run.side_effect = OSError("private launch details")
    elif fault == "owner":
        owners.side_effect = ca.AcquisitionBlocked(code)
    with pytest.raises(ca.AcquisitionBlocked, match=f"^{code}$"):
        ca._query_windows(9444)
    if fault == "tcp":
        run.assert_not_called()
    if fault != "owner":
        owners.assert_not_called()


@pytest.mark.parametrize("fault", [None, "absent", "foreign", "reparse", "readback"])
def test_wakehub_acl_preparation_touches_only_pinned_enrollment_state(monkeypatch, tmp_path, fault):
    local = tmp_path / "Local"
    custody = object.__new__(ca._WakeHubEnrollmentACL)
    custody.local = local
    checked, repaired, created = [], [], []

    def parent(path, **kwargs):
        assert path == local / "AI-Commerce" and not kwargs
        return "AI-Commerce"

    def relative(parent_handle, name, *, directory, repair_acl=False, optional=False):
        assert optional
        if name == "WakeHub":
            assert (parent_handle, directory, repair_acl) == ("AI-Commerce", True, False)
        else:
            assert repair_acl
            assert (parent_handle, directory) == (("WakeHub", True) if name == "Enrollment" else ("Enrollment", False))
        if fault == "reparse" and name == "runtime-config.json":
            custody._blocked()
        return name if fault != "absent" and name in {
            "WakeHub", "Enrollment", "runtime-config.json", "enrollment.sqlite3",
        } else None

    def create(parent_handle, name, *, directory):
        assert fault == "absent" and directory
        created.append((parent_handle, name))
        return name

    def owner(handle):
        checked.append(handle)
        if fault == "foreign" and handle == "enrollment.sqlite3":
            raise ca._EnrollmentHold("WAKEHUB_ENROLLMENT_FOREIGN_OWNER")

    def repair(handle, *, directory):
        expected = ["Enrollment"] if fault == "absent" else ["Enrollment", "runtime-config.json", "enrollment.sqlite3"]
        assert checked == expected
        assert directory == (handle == "Enrollment")
        repaired.append(handle)
        if fault == "readback" and handle == "runtime-config.json":
            custody._blocked()

    monkeypatch.setattr(custody, "_pin_path", parent)
    monkeypatch.setattr(custody, "_relative", relative)
    monkeypatch.setattr(custody, "_create", create)
    monkeypatch.setattr(custody, "_owner", owner)
    monkeypatch.setattr(custody, "_repair", repair)
    if fault in (None, "absent"):
        custody.prepare()
        assert repaired == checked
        assert created == ([("AI-Commerce", "WakeHub"), ("WakeHub", "Enrollment")] if fault else [])
    else:
        with pytest.raises(ca._EnrollmentHold):
            custody.prepare()
        assert repaired == (["Enrollment", "runtime-config.json"] if fault == "readback" else [])


def test_wakehub_acl_preserves_valid_object_without_rewriting_its_dacl():
    custody = object.__new__(ca._WakeHubEnrollmentACL)
    custody._acl = Mock()
    custody._owner = Mock(side_effect=AssertionError("valid ACL needs no repair"))
    custody._repair(123, directory=True)
    custody._acl.assert_called_once_with(123, exact=True, inherit=True)


@pytest.mark.parametrize("case", ["absent", "private", "repair", "foreign", "unsafe", "expired"])
def test_project_setup_acl_is_limited_to_the_fixed_runtime_parent(tmp_path, case):
    custody = object.__new__(ca._WakeHubEnrollmentACL)
    custody.local = tmp_path
    trace = Mock()
    custody._pin_path = trace.pin
    custody._relative = trace.relative
    custody._owner = trace.owner
    custody._acl = trace.acl
    custody._create = trace.create
    custody._repair = trace.repair
    trace.pin.return_value = 1
    trace.relative.return_value = None if case in ("absent", "expired") else 2
    blocked = ca._EnrollmentHold("ENROLLMENT_NATIVE_CUSTODY_UNPROVEN")
    if case == "repair":
        trace.acl.side_effect = blocked
    if case == "foreign":
        trace.owner.side_effect = ca._EnrollmentHold("WAKEHUB_ENROLLMENT_FOREIGN_OWNER")
    if case == "unsafe":
        trace.relative.side_effect = blocked
    if case == "expired":
        trace.authorize.side_effect = ValueError("WAKEHUB_PROJECT_APPROVAL_EXPIRED")
    if case in ("foreign", "unsafe", "expired"):
        with pytest.raises(ValueError):
            custody.prepare_runtime_parent(trace.authorize)
    else:
        custody.prepare_runtime_parent(trace.authorize)
    expected = [call.pin(tmp_path / "AI-Commerce"),
                call.relative(1, "WakeHub", directory=True, repair_acl=True, optional=True)]
    if case in ("absent", "expired"):
        expected += [call.authorize()]
        if case == "absent":
            expected += [call.create(1, "WakeHub", directory=True)]
    elif case != "unsafe":
        expected += [call.owner(2)]
        if case != "foreign":
            expected += [call.acl(2)]
            if case == "repair":
                expected += [call.authorize(), call.repair(2, directory=True)]
    assert trace.mock_calls == expected


@pytest.mark.parametrize("readback_proven", [False, True])
def test_wakehub_acl_repairs_dacl_and_requires_exact_readback(readback_proven):
    import ctypes
    from ctypes import wintypes

    custody = object.__new__(ca._WakeHubEnrollmentACL)
    custody.c, custody.w, custody.sid = ctypes, wintypes, "S-1-5-21-4-5-6-1001"
    blocked = ca._EnrollmentHold("ENROLLMENT_NATIVE_CUSTODY_UNPROVEN")
    custody._acl = Mock(side_effect=[blocked, None if readback_proven else blocked])
    custody._owner = Mock()

    def descriptor(sddl, revision, output, unused):
        assert sddl == f"D:P(A;OICI;FA;;;{custody.sid})" and revision == 1 and unused is None
        output._obj.value = 100
        return True

    def get_dacl(sd, present, output, defaulted):
        assert sd.value == 100
        present._obj.value = 1
        output._obj.value = 200
        return True

    def set_dacl(handle, kind, info, owner, group, dacl, sacl):
        assert (handle, kind, info, dacl.value) == (123, 1, 0x80000004, 200)
        assert owner is group is sacl is None
        custody._owner.assert_called_once_with(handle)
        return 0

    custody.a = SimpleNamespace(ConvertStringSecurityDescriptorToSecurityDescriptorW=descriptor,
                                GetSecurityDescriptorDacl=get_dacl, SetSecurityInfo=set_dacl)
    custody.k = SimpleNamespace(LocalFree=Mock())
    if readback_proven:
        custody._repair(123, directory=True)
    else:
        with pytest.raises(ca._EnrollmentHold, match="ENROLLMENT_NATIVE_CUSTODY_UNPROVEN"):
            custody._repair(123, directory=True)
    custody._acl.assert_called_with(123, exact=True, inherit=True)
    assert custody.k.LocalFree.call_args.args[0].value == 100


@pytest.mark.parametrize("elevated", [False, True])
def test_protocol_session_uses_token_and_session_without_opening_lock_desktop(monkeypatch, elevated):
    import ctypes

    def session(_pid, target):
        target._obj.value = 7
        return True

    def elevation(_token, info_class, target, _size, _returned):
        assert info_class == 20
        target._obj.value = int(elevated)
        return True

    kernel = SimpleNamespace(GetCurrentProcess=Mock(return_value=1), GetCurrentProcessId=Mock(return_value=42),
                             ProcessIdToSessionId=Mock(side_effect=session), CloseHandle=Mock())
    security = SimpleNamespace(OpenProcessToken=Mock(return_value=True),
                               GetTokenInformation=Mock(side_effect=elevation))
    desktop = SimpleNamespace(OpenInputDesktop=Mock(return_value=None), CloseDesktop=Mock())
    libraries = {"kernel32": kernel, "advapi32": security, "user32": desktop}
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_: libraries[name], raising=False)
    monkeypatch.setattr(ca, "os", SimpleNamespace(name="nt"))

    if elevated:
        with pytest.raises(ca.AcquisitionBlocked, match="^ELEVATED_CHROME_DISALLOWED$"):
            ca._interactive_session(protocol_only=True)
    else:
        assert ca._interactive_session(protocol_only=True) == 7
    desktop.OpenInputDesktop.assert_not_called()
    kernel.CloseHandle.assert_called_once()
    with pytest.raises(ca.AcquisitionBlocked, match="^WINDOWS_INTERACTIVE_REQUIRED$"):
        ca._interactive_session()
    desktop.OpenInputDesktop.assert_called_once()


@pytest.mark.skipif(os.name != "nt", reason="Native Windows paths")
@pytest.mark.parametrize("channel, failure, alongside_stable", [
    ("7", None, False), ("7-preview", None, False), ("7.7", None, False), ("7.12.3", None, False),
    ("7.7", "missing", False), ("7.7", "reparse", False), ("7.7", "foreign-owner", False),
    ("7.7", "unsigned", False), ("7.7", "old-major", False),
    ("7.7", "reparse", True), ("7.7", "foreign-owner", True),
    ("7.7", "unsigned", True), ("7.7", "old-major", True),
])
def test_powershell_resolver_fails_closed_on_machine_install_evidence(
        tmp_path, monkeypatch, channel, failure, alongside_stable):
    root = tmp_path.resolve() / "Program Files"
    installed = root / "PowerShell" / channel / "pwsh.exe"
    installed.parent.mkdir(parents=True)
    if failure != "missing":
        installed.touch()
    stable = root / "PowerShell" / "7" / "pwsh.exe"
    if alongside_stable:
        stable.parent.mkdir()
        stable.touch()
    shadow = tmp_path / "PRIVATE_CALLER_BIN"
    shadow.mkdir()
    (shadow / "pwsh.exe").touch()
    (shadow / "powershell.exe").touch()
    monkeypatch.setenv("PATH", str(shadow))
    monkeypatch.setenv("ProgramFiles", str(shadow))
    monkeypatch.setattr(ca, "_native_program_files", lambda: root)
    no_links = ca._no_links
    if failure == "reparse":
        monkeypatch.setattr(ca, "_no_links", lambda path: path != installed.parent and no_links(path))
    checked = []

    def custody(path):
        checked.append(path)
        if path == installed and failure == "foreign-owner":
            raise ca.AcquisitionBlocked("POWERSHELL_UNAVAILABLE")

    monkeypatch.setattr(ca, "_verify_powershell_custody", custody)
    monkeypatch.setattr(ca, "_microsoft_signed_powershell", lambda path: path != installed or failure != "unsigned")
    monkeypatch.setattr(ca, "_powershell_file_major", lambda path: 5 if path == installed and failure == "old-major" else 7)
    if alongside_stable:
        assert ca._powershell() == stable
    elif failure:
        with pytest.raises(ca.AcquisitionBlocked, match="^POWERSHELL_UNAVAILABLE$"):
            ca._powershell()
    else:
        assert ca._powershell() == installed
    expected_checks = [stable] if alongside_stable else []
    if failure not in {"missing", "reparse"}:
        expected_checks.append(installed)
    assert checked == expected_checks


def fixture(tmp_path):
    home = tmp_path / "local"
    base = home / "AI-Commerce"
    profile_root = base / "Chrome-Doorbell"
    (profile_root / "Default").mkdir(parents=True)
    executable = tmp_path / "chrome.exe"
    executable.write_bytes(b"stub")
    repo = tmp_path / "checkout"
    repo.mkdir()
    config = base / "chrome.json"
    data = {
        "version": 1,
        "executable": str(executable),
        "user_data_dir": str(profile_root),
        "profile_directory": "Default",
        "cdp_endpoint": "http://127.0.0.1:9222",
        "allow_launch": True,
        "exclusive_user_data": True,
    }
    config.write_text(json.dumps(data), encoding="utf-8")
    return config, repo, home, data


def read(config, repo, home):
    return ca.load_environment(config, repo, local_app_data=home)


def owner(env, *, pid=123, session=1):
    return {"ProcessId": pid, "ExecutablePath": str(env.executable),
            "CommandLine": "trusted browser", "SessionId": session}


def args(env):
    return env.command()


def read_inventory(env, *, pid=123, session=1):
    return {"listeners": [{"LocalAddress": "127.0.0.1", "OwningProcess": pid}],
            "processes": [owner(env, pid=pid, session=session)]}


def test_environment_command_exact_profile_and_no_automation_flag(tmp_path):
    env = read(*fixture(tmp_path)[:3])
    assert env.port == 9222
    assert f"--user-data-dir={env.user_data_dir}" in env.command()
    assert "--profile-directory=Default" in env.command()
    assert "--remote-debugging-address=127.0.0.1" in env.command()
    assert "--enable-automation" not in env.command()
    assert not any("--no-sandbox" in x for x in env.command())
    assert not any("chatgpt.com" in x for x in env.command())


@pytest.mark.parametrize("sid,created,allowed", [
    ("S-1-5-21-1-2-3-1001", "2026-11-05T01:00:00Z", True),
    ("S-1-5-21-1-2-3-1002", "2026-11-05T01:00:00Z", False),
    (None, "2026-11-05T01:00:00Z", False),
    ("S-1-5-21-1-2-3-1001", None, False),
    ("S-1-5-21-1-2-3-1001", "", False),
])
def test_enrolled_d5_owner_requires_sid_and_creation_time(tmp_path, sid, created, allowed):
    env = read(*fixture(tmp_path)[:3])
    snapshot = read_inventory(env)
    snapshot["processes"][0].update(OwnerSid=sid, CreationDate=created)
    def probe():
        return ca.evaluate(env, snapshot, session_id=1, parse=lambda _: args(env),
                           expected_sid="S-1-5-21-1-2-3-1001")
    if allowed:
        assert probe() == ("OWNED", 123)
    else:
        with pytest.raises(ca.AcquisitionBlocked, match="BROWSER_OWNERSHIP_UNPROVEN"):
            probe()


@pytest.mark.parametrize("extra", ["split", "duplicate", "uppercase"])
def test_ambiguous_profile_switch_is_never_absent(tmp_path, extra):
    env = read(*fixture(tmp_path)[:3])
    command = env.command()
    if extra == "split":
        command = [x for x in command if not x.startswith("--user-data-dir=")]
        command += ["--user-data-dir", str(env.user_data_dir)]
    elif extra == "duplicate":
        command += [f"--user-data-dir={env.user_data_dir}"]
    else:
        command = [x.replace("--user-data-dir=", "--USER-DATA-DIR=") for x in command]
    with pytest.raises(ca.AcquisitionBlocked, match="BROWSER_OWNERSHIP_UNPROVEN"):
        ca.evaluate(env, {"listeners": [], "processes": [owner(env)]}, session_id=1, parse=lambda _: command)


def test_old_acquisition_playwright_attach_never_closes_browser_or_reads_pages(monkeypatch, tmp_path):
    import sys
    import types
    env = read(*fixture(tmp_path)[:3])
    events = []
    class Browser:
        def is_connected(self): return True
        def close(self): pytest.fail("browser close forbidden")
        @property
        def contexts(self): pytest.fail("content access forbidden")
    class Chromium:
        def connect_over_cdp(self, endpoint, timeout):
            events.append((endpoint, timeout))
            return Browser()
    class Client:
        chromium = Chromium()
        def __enter__(self): return self
        def __exit__(self, *_): events.append("transport-stopped")
    monkeypatch.setitem(sys.modules, "playwright.sync_api", types.SimpleNamespace(sync_playwright=Client))
    ca.verify_playwright_attach(env)
    assert events == [(env.endpoint, 3000), "transport-stopped"]


@pytest.mark.parametrize("patch,expected", [
    ({"exclusive_user_data": False}, "CONFIG_INVALID"),
    ({"allow_launch": "true"}, "CONFIG_INVALID"),
    ({"profile_directory": "..\\Default"}, "CONFIG_INVALID"),
    ({"cdp_endpoint": "http://0.0.0.0:9222"}, "CDP_ENDPOINT_INVALID"),
    ({"cdp_endpoint": "http://127.0.0.1:9222/json"}, "CDP_ENDPOINT_INVALID"),
    ({"cdp_endpoint": "https://127.0.0.1:9222"}, "CDP_ENDPOINT_INVALID"),
    ({"cdp_endpoint": "http://127.0.0.1:22"}, "CDP_ENDPOINT_INVALID"),
])
def test_invalid_config_fails_closed(tmp_path, patch, expected):
    config, repo, home, data = fixture(tmp_path)
    config.write_text(json.dumps({**data, **patch}))
    with pytest.raises(ca.AcquisitionBlocked, match=expected):
        read(config, repo, home)


def test_reject_cross_project_profile_and_default_chrome(tmp_path):
    config, repo, home, data = fixture(tmp_path)
    outside = tmp_path / "AIOS-Local" / "Profile"
    (outside / "Default").mkdir(parents=True)
    data["user_data_dir"] = str(outside)
    config.write_text(json.dumps(data))
    with pytest.raises(ca.AcquisitionBlocked, match="PROFILE_NOT_DEDICATED"):
        read(config, repo, home)


def test_duplicate_keys_rejected(tmp_path):
    config, repo, home, data = fixture(tmp_path)
    config.write_text(json.dumps(data)[:-1] + ', "allow_launch": true}')
    with pytest.raises(ca.AcquisitionBlocked, match="CONFIG_DUPLICATE_KEY"):
        read(config, repo, home)


def test_config_cannot_live_in_checkout(tmp_path):
    config, repo, home, data = fixture(tmp_path)
    inside = repo / "config.json"
    inside.write_text(json.dumps(data))
    with pytest.raises(ca.AcquisitionBlocked, match="CONFIG_IN_REPOSITORY"):
        read(inside, repo, home)


def test_owner_requires_exact_process_profile_port_and_session(tmp_path):
    env = read(*fixture(tmp_path)[:3])
    snapshot = read_inventory(env)
    assert ca.evaluate(env, snapshot, session_id=1,
                       parse=lambda _: args(env)) == ("OWNED", 123)
    with pytest.raises(ca.AcquisitionBlocked, match="BROWSER_OWNERSHIP_UNPROVEN"):
        ca.evaluate(env, snapshot, session_id=2, parse=lambda _: args(env))
    with pytest.raises(ca.AcquisitionBlocked, match="BROWSER_OWNERSHIP_UNPROVEN"):
        ca.evaluate(env, snapshot, session_id=1,
                    parse=lambda _: args(env) + ["--remote-debugging-port=9223"])


def test_absent_port_and_unclaimed_profile(tmp_path):
    env = read(*fixture(tmp_path)[:3])
    assert ca.evaluate(env, {"listeners": [], "processes": []},
                       session_id=1) == ("ABSENT", None)
    with pytest.raises(ca.AcquisitionBlocked, match="PROFILE_ALREADY_ACTIVE_NO_CDP"):
        ca.evaluate(env, {"listeners": [], "processes": [owner(env)]},
                    session_id=1, parse=lambda _: args(env))


def test_wrong_owner_or_non_loopback_never_attached(tmp_path):
    env = read(*fixture(tmp_path)[:3])
    snap = read_inventory(env)
    snap["listeners"][0]["LocalAddress"] = "0.0.0.0"
    with pytest.raises(ca.AcquisitionBlocked, match="CDP_NOT_LOOPBACK_OWNED"):
        ca.evaluate(env, snap, session_id=1, parse=lambda _: args(env))
    snap["listeners"][0]["LocalAddress"] = "127.0.0.1"
    snap["listeners"][0]["OwningProcess"] = 999
    with pytest.raises(ca.AcquisitionBlocked, match="BROWSER_OWNERSHIP_UNPROVEN"):
        ca.evaluate(env, snap, session_id=1, parse=lambda _: args(env))


def test_ambiguous_listener_and_unknown_process_are_blocked(tmp_path):
    env = read(*fixture(tmp_path)[:3])
    snap = read_inventory(env)
    snap["listeners"].append(snap["listeners"][0].copy())
    with pytest.raises(ca.AcquisitionBlocked, match="BROWSER_OWNERSHIP_UNPROVEN"):
        ca.evaluate(env, snap, session_id=1, parse=lambda _: args(env))
    snap["listeners"] = []
    snap["processes"][0]["CommandLine"] = None
    with pytest.raises(ca.AcquisitionBlocked, match="BROWSER_OWNERSHIP_UNPROVEN"):
        ca.evaluate(env, snap, session_id=1, parse=lambda _: args(env))


def test_no_real_process_or_network_in_synthetic_tests(monkeypatch, tmp_path):
    env = read(*fixture(tmp_path)[:3])
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_k: pytest.fail("Chrome launch forbidden"))
    monkeypatch.setattr(ca, "_query_windows", lambda *_a: pytest.fail("real Windows probe forbidden"))
    assert ca.evaluate(env, {"listeners": [], "processes": []},
                       session_id=1) == ("ABSENT", None)
    if os.name != "nt":
        with pytest.raises(ca.AcquisitionBlocked, match="WINDOWS_INTERACTIVE_REQUIRED"):
            ca.run(env, launch=True, opt_in=True)


# These tests exercise the production command and CDP decision gates without
# attaching to a browser, contacting Google, or starting Windows processes.

def _cdp_payload(env, **overrides):
    return {
        "Browser": "Chrome/156.0.0.0",
        "Protocol-Version": "1.3",
        "webSocketDebuggerUrl": f"ws://127.0.0.1:{env.port}/devtools/browser/fixture"
    } | overrides


class FakeResponse:
    status = 200
    def __init__(self, payload):
        self.body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, _limit):
        return self.body


@pytest.mark.parametrize("payload,allowed", [
    (None, True),
    ({"Browser": "NotChrome/1.0"}, False),
    ({"Protocol-Version": "unexpected"}, False),
    ({"webSocketDebuggerUrl": "ws://127.0.0.1:9555/devtools/browser/fixture"}, False),
    ({"webSocketDebuggerUrl": "ws://attacker.invalid:9222/devtools/browser/fixture"}, False),
    ({"webSocketDebuggerUrl": "ws://127.0.0.1:9222/other"}, False),
])
def test_cdp_handshake_requires_real_browser_protocol(monkeypatch, tmp_path, payload, allowed):
    env = read(*fixture(tmp_path)[:3])
    captures = []
    class FakeOpener:
        def open(self, request, timeout):
            captures.append((request.full_url, timeout))
            body = _cdp_payload(env, **(payload or {}))
            return FakeResponse(body)
    monkeypatch.setattr(ca, "build_opener", lambda *args: FakeOpener())
    if allowed:
        ca._probe_cdp(env)
    else:
        with pytest.raises(ca.AcquisitionBlocked, match="CDP_PROTOCOL_UNAVAILABLE"):
            ca._probe_cdp(env)
    assert captures == [("http://127.0.0.1:9222/json/version", 2)]


def test_cdp_rejects_timeout_invalid_json_and_oversized_response(monkeypatch, tmp_path):
    env = read(*fixture(tmp_path)[:3])
    class FakeOpener:
        def __init__(self, payload=None, fail=False):
            self.payload, self.fail = payload, fail
        def open(self, request, timeout):
            if self.fail:
                raise TimeoutError("simulated")
            return FakeResponse(self.payload)
    for payload, fail in [(b"not json", False), (b"x" * 8193, False), (None, True)]:
        monkeypatch.setattr(ca, "build_opener", lambda *a, _p=payload, _f=fail: FakeOpener(_p, _f))
        with pytest.raises(ca.AcquisitionBlocked, match="CDP_PROTOCOL_UNAVAILABLE"):
            ca._probe_cdp(env)


def _fake_windows_run(monkeypatch, *, states, outcome=None):
    import types
    monkeypatch.setattr(ca, "os", types.SimpleNamespace(name="nt", environ=dict(os.environ)))
    monkeypatch.setattr(ca, "_interactive_session", lambda: 5)
    monkeypatch.setattr(ca, "_require_operator_control", lambda env: None)
    monkeypatch.setattr(ca, "_verify_google_chrome", lambda env: None)
    monkeypatch.setattr(ca, "_query_windows", lambda port: {})
    monkeypatch.setattr(ca.time, "sleep", lambda seconds: None)
    handshake = []
    monkeypatch.setattr(ca, "_probe_cdp", lambda env: handshake.append(env.port))
    states = iter(states)
    monkeypatch.setattr(ca, "evaluate", lambda env, data, session_id: next(states))
    spawns = []
    class Child:
        pid = 500
        def poll(self): return outcome
    def fake_spawn(command, **kwargs):
        spawns.append((command, kwargs))
        return Child()
    monkeypatch.setattr(ca.subprocess, "Popen", fake_spawn)
    return spawns, handshake


def test_launch_one_process_and_real_cdp_verification_gate(monkeypatch, tmp_path):
    env = read(*fixture(tmp_path)[:3])
    spawns, handshake = _fake_windows_run(monkeypatch, states=[
        ("ABSENT", None), ("OWNED", 500)])
    result = ca.run(env, launch=True, opt_in=True)
    assert result["status"] == "READY_ATTACH" and result["cdp_verified"]
    assert result["launched"] is True
    assert handshake == [9222] and len(spawns) == 1
    command, options = spawns[0]
    assert command == env.command()
    assert options["env"] == ca._child_environment()
    assert "GITHUB_TOKEN" not in options["env"]


def test_launch_unknown_owner_does_not_retry(monkeypatch, tmp_path):
    env = read(*fixture(tmp_path)[:3])
    spawns, _ = _fake_windows_run(monkeypatch, states=[
        ("ABSENT", None), ("OWNED", 501)])
    with pytest.raises(ca.AcquisitionBlocked, match="LAUNCH_OWNER_MISMATCH"):
        ca.run(env, launch=True, opt_in=True)
    assert len(spawns) == 1


def test_probe_owned_requires_handshake(monkeypatch, tmp_path):
    env = read(*fixture(tmp_path)[:3])
    spawns, handshake = _fake_windows_run(monkeypatch, states=[("OWNED", 123)])
    assert ca.run(env, launch=False, opt_in=False)["cdp_verified"] is True
    assert handshake == [9222] and not spawns


@pytest.mark.parametrize(("opt_in", "allow_launch"), [(False, True), (True, False)])
def test_launch_not_authorized_has_no_spawn(monkeypatch, tmp_path, opt_in, allow_launch):
    config, repo, home, data = fixture(tmp_path)
    config.write_text(json.dumps(dict(data, allow_launch=allow_launch)), encoding="utf-8")
    env = read(config, repo, home)
    spawns, _ = _fake_windows_run(monkeypatch, states=[("ABSENT", None)])
    with pytest.raises(ca.AcquisitionBlocked, match="LAUNCH_NOT_AUTHORIZED"):
        ca.run(env, launch=True, opt_in=opt_in)
    assert not spawns


def test_child_environment_is_allowlist_not_blacklist(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "private")
    monkeypatch.setenv("AI_COMMERCE_OTHER_SECRET", "private")
    monkeypatch.setenv("AIOS_TOKEN", "private")
    child = ca._child_environment()
    assert "GITHUB_TOKEN" not in child
    assert "AI_COMMERCE_OTHER_SECRET" not in child
    assert "AIOS_TOKEN" not in child


def test_google_signature_fails_closed(monkeypatch, tmp_path):
    import types
    env = read(*fixture(tmp_path)[:3])
    monkeypatch.setattr(ca, "_powershell", lambda: tmp_path / "pwsh.exe")
    monkeypatch.setattr(ca.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=1, stdout=b""))
    with pytest.raises(ca.AcquisitionBlocked, match="CHROME_EXECUTABLE_UNTRUSTED"):
        ca._verify_google_chrome(env)


def test_private_control_checks_config_and_profile(monkeypatch, tmp_path):
    from ai_commerce.remote import local_completion_handoff
    env = read(*fixture(tmp_path)[:3])
    seen = []
    monkeypatch.setattr(local_completion_handoff, "_private_identity", seen.append)
    ca._require_operator_control(env)
    assert seen == [env.config_path, env.user_data_dir,
                    env.user_data_dir / env.profile_directory]


def test_actual_windows_command_line_quoting_when_available():
    if os.name != "nt":
        pytest.skip("Win32 parsing only available on Windows")
    command = '"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" "--user-data-dir=C:\\Users\\My User\\Chrome" --profile-directory=Default'
    argv = ca._commandline_argv(command)
    assert argv[0].endswith("chrome.exe")
    assert argv[1] == r"--user-data-dir=C:\Users\My User\Chrome"
    assert argv[2] == "--profile-directory=Default"


def test_attended_d5_cdp_wrapper_fixed_user_only_modes_and_no_send():
    script = (Path(__file__).resolve().parents[1] /
              "scripts" / "AI-Commerce-D5-Attended-CDP.ps1").read_text(encoding="utf-8")
    assert "ValidateSet('Inspect', 'RepairConfig', 'StartCDP', 'PrepareChat')" in script
    assert "LOCAL_OPERATOR_ONLY" in script
    assert "INTERACTIVE_SESSION_REQUIRED" in script
    assert "USE_NON_ELEVATED_POWERSHELL" in script
    assert "CHECKOUT_REPOSITORY_UNVERIFIED" in script
    assert "CHECKOUT_TRACKED_CHANGES" in script
    assert "EXISTING_PRIVATE_CONFIG_REQUIRED" in script
    assert "PRIVATE_CONFIG_AMBIGUOUS_EXPLICIT_PATH_REQUIRED" in script
    assert "START-CDP-9333" in script
    assert "CONFIG_NOT_EXACT_9333" in script
    assert "http://127.0.0.1:9333" in script
    assert "PREPARE-EXACT-CHAT" in script
    assert "ai_commerce.remote.chrome_acquisition" in script
    assert "ai_commerce.remote.wake_readiness_flow" in script
    assert "--opt-in-open-chat" in script
    assert "--opt-in" in script
    assert "Get-Command python.exe" in script
    assert "PYTHONPATH" in script
    assert "D5_WAKE_SENT=False" in script
    assert "READY_FOR_PREPARE_NO_SEND" in script
    assert "wake-readiness.json" in script
    assert "Status" not in script.split("ValidateSet(", 1)[1].split(")", 1)[0]
    for forbidden in (
        "Invoke-Expression", "iex ", "Start-Process", "Stop-Process",
        "Stop-ScheduledTask", "Register-ScheduledTask", "New-ScheduledTask",
        "Remove-Item -Recurse", "Set-Content", "Out-File",
        "send-once", "local_wake_entry send", "deliver_wake",
        "chrome.exe --remote-debugging-port",
    ):
        assert forbidden not in script


def test_attended_d5_repair_is_explicit_local_fixed_port_write_only():
    """No public Issue payload can choose config or invoke a private write."""
    script = (Path(__file__).resolve().parents[1] /
              "scripts" / "AI-Commerce-D5-Attended-CDP.ps1").read_text(encoding="utf-8")
    repair_start = script.index("if ($Mode -eq 'RepairConfig')")
    repair_end = script.index("if ($Mode -eq 'PrepareChat')", repair_start)
    repair = script[repair_start:repair_end]
    assert "REPAIR_FIXED_CANDIDATES_ONLY" in repair
    for known in (
        r"Chrome-Acquisition\config.json", "chrome.json", "chrome-acquisition.json",
    ):
        assert known in repair
    for guard in (
        "REPAIR_KNOWN_CONFIG_ABSENT", "REPAIR_KNOWN_CONFIG_AMBIGUOUS",
        "REPAIR_PREFLIGHT_UNVERIFIED", "REPAIR_BROWSER_STATE_NOT_IDLE",
        "REPAIR_CONFIG_SCHEMA_CHANGED", "REPAIR_CONFIG_CHANGED_RECHECK",
        "REPAIR_STAGED_ACL_UNVERIFIED", "REPAIR_STAGING_UNVERIFIED",
        "REPAIR_POST_WRITE_UNKNOWN_RECONCILE",
    ):
        assert guard in repair
    assert "$preflightExit = $LASTEXITCODE" in repair
    assert "Get-Repair-Preflight-Code -Lines $preflight" in repair
    assert "Stop-Bounded ('REPAIR_PREFLIGHT_' + $cause)" in repair
    assert repair.index("Stop-Bounded ('REPAIR_PREFLIGHT_' + $cause)") < repair.index(
        "Read-Host 'Type REPAIR-CONFIG-9333")
    assert "REPAIR_REPARSE_DENIED" in repair
    assert "REPAIR_REPARSE_CHECK_UNAVAILABLE" in repair
    assert "[IO.FileAttributes]::ReparsePoint" in repair
    assert "REPAIR-CONFIG-9333" in repair
    assert repair.index("REPAIR-CONFIG-9333") < repair.index("[IO.File]::Replace(")
    assert repair.index("Get-Acl -LiteralPath $ChromeConfig") < repair.index("WriteAllText(")
    assert repair.index("Set-Acl -LiteralPath $stage") < repair.index("WriteAllText(")
    assert "Get-FileHash -LiteralPath $ChromeConfig -Algorithm SHA256" in repair
    assert "[IO.File]::Replace($stage, $ChromeConfig, $backup, $false)" in repair
    assert "CONFIG_9333_UPDATED_NO_LAUNCH" in repair
    assert "CONFIG_9333_ALREADY" in repair
    assert "D5_WAKE_SENT=False" in repair
    assert "CHROME_ACQUISITION_BLOCKED" not in repair  # collapse private errors
    for forbidden in ("GITHUB_EVENT_PATH", "github.rest", "local_wake_entry",
                      "wake_adapter", "subprocess.Popen", "LaunchChrome",
                      "Invoke-Expression", "iex ", "Move-Item -Force"):
        assert forbidden not in repair


def test_repair_preflight_diagnostic_contract_has_exact_source_owned_code_catalog():
    script = (Path(__file__).resolve().parents[1] /
              "scripts" / "AI-Commerce-D5-Attended-CDP.ps1").read_text(encoding="utf-8")
    acquisition = (Path(__file__).resolve().parents[1] /
                   "src" / "ai_commerce" / "remote" / "chrome_acquisition.py").read_text(encoding="utf-8")
    helper = script.split("function Get-Repair-Preflight-Code", 1)[1].split(
        "if ($env:GITHUB_ACTIONS", 1)[0]
    literal_enum = helper.split("$allowed = @(", 1)[1].split("\n    )", 1)[0]
    allowed = set(re.findall(r"'([A-Z0-9_]{3,90})'", literal_enum))
    defined = set(re.findall(r'AcquisitionBlocked\("([A-Z0-9_]+)"\)', acquisition))
    assert allowed == defined - ca._ATTENDED_CLI_INVENTORY_HOLDS and len(allowed) >= 25
    assert "CHROME_ACQUISITION_BLOCKED: ([A-Z0-9_]{1,90})$" in helper
    assert "$seen.Count -ne 1" in helper
    assert "Write-Output $value" not in helper
    assert "Write-Host $value" not in helper
    assert "Write-Error $value" not in helper
    assert "Invoke-Expression" not in helper
    assert "Out-File" not in helper
    assert "D5_WAKE_SENT=False" in script
    assert "[IO.File]::Replace(" in script


@pytest.mark.parametrize("code", [*sorted(ca._WINDOWS_PROBE_FAILURE_CODES), "CHROME_OBSERVATION_CHANGED"])
def test_attended_probe_reports_legacy_code_for_inventory_holds(monkeypatch, capsys, code):
    monkeypatch.setenv("LOCALAPPDATA", "local")
    monkeypatch.setattr(ca, "load_environment", Mock())
    monkeypatch.setattr(ca, "run", Mock(side_effect=ca.AcquisitionBlocked(code)))

    assert ca.main(["probe", "--config", "chrome.json", "--checkout", "."]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "CHROME_ACQUISITION_BLOCKED: WINDOWS_PROBE_UNAVAILABLE\n"


def test_repair_preflight_diagnostic_decoder_native_powershell(tmp_path):
    """Execute only the isolated read-only enum filter on actual Windows PS."""
    if os.name != "nt":
        pytest.skip("Windows PowerShell native-only filter verification")
    shell = str(ca._powershell())
    script = (Path(__file__).resolve().parents[1] /
              "scripts" / "AI-Commerce-D5-Attended-CDP.ps1").read_text(encoding="utf-8")
    isolated = "function Get-Repair-Preflight-Code" + script.split(
        "function Get-Repair-Preflight-Code", 1)[1].split("if ($env:GITHUB_ACTIONS", 1)[0]
    synthetic = r"""
$ErrorActionPreference = 'Stop'
$cases = @(
    @{ Rows=@('CHROME_ACQUISITION_BLOCKED: OPERATOR_OWNERSHIP_UNPROVEN'); Expected='OPERATOR_OWNERSHIP_UNPROVEN' },
    @{ Rows=@('python.exe : CHROME_ACQUISITION_BLOCKED: PROFILE_ALREADY_ACTIVE_NO_CDP'); Expected='PROFILE_ALREADY_ACTIVE_NO_CDP' },
    @{ Rows=@('CHROME_ACQUISITION_BLOCKED: WINDOWS_INTERACTIVE_REQUIRED'); Expected='WINDOWS_INTERACTIVE_REQUIRED' },
    @{ Rows=@('CHROME_ACQUISITION_BLOCKED: UNTRUSTED_SECRET_CODE'); Expected='UNVERIFIED' },
    @{ Rows=@('PRIVATE SECRET PATH=foo', 'Traceback (most recent call last)'); Expected='UNVERIFIED' },
    @{ Rows=@('CHROME_ACQUISITION_BLOCKED: CONFIG_INVALID', 'CHROME_ACQUISITION_BLOCKED: PROFILE_LOCKED'); Expected='UNVERIFIED' },
    @{ Rows=@('CHROME_ACQUISITION_BLOCKED: CONFIG_INVALID', 'PRIVATE_SECRET_123'); Expected='CONFIG_INVALID' }
)
foreach ($case in $cases) {
    $actual = Get-Repair-Preflight-Code -Lines $case.Rows
    if ($actual -cne $case.Expected) { throw 'FILTER_MISMATCH' }
}
Write-Output 'D5_REPAIR_PREFLIGHT_ENUM_FILTER_PASS'
"""
    standalone = tmp_path / "d5-enum-filter.ps1"
    standalone.write_text(isolated + "\n" + synthetic, encoding="utf-8")
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(standalone)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=False, timeout=25)
    assert result.returncode == 0, result.stderr[-1300:]
    assert result.stdout.strip() == "D5_REPAIR_PREFLIGHT_ENUM_FILTER_PASS"
    assert "PRIVATE_SECRET_123" not in result.stdout


def test_d5_repair_config_parent_path_is_valid_and_bounded():
    script = (Path(__file__).resolve().parents[1] /
              "scripts" / "AI-Commerce-D5-Attended-CDP.ps1").read_text(encoding="utf-8")
    repair = script.split("if ($Mode -eq 'RepairConfig')", 1)[1].split(
        "if ($Mode -eq 'PrepareChat')", 1)[0]
    assert "$dir = [IO.Path]::GetDirectoryName($ChromeConfig)" in repair
    assert "Split-Path -LiteralPath $ChromeConfig -Parent" not in script
    assert "GetDirectoryName($ChromeConfig)" in repair.split(
        "Read-Host 'Type REPAIR-CONFIG-9333", 1)[1]
    assert repair.index("GetDirectoryName($ChromeConfig)") < repair.index(
        "[IO.File]::Open($stage")
    assert "D5_WAKE_SENT=False" in repair


def test_d5_repair_config_parent_path_native_windows(tmp_path):
    """PowerShell 7 path selection on synthetic input."""
    if os.name != "nt":
        pytest.skip("Windows-only PowerShell path acceptance")
    shell = str(ca._powershell())
    source = (Path(__file__).resolve().parents[1] /
              "scripts" / "AI-Commerce-D5-Attended-CDP.ps1").read_text(encoding="utf-8")
    repair = source.split("if ($Mode -eq 'RepairConfig')", 1)[1].split(
        "if ($Mode -eq 'PrepareChat')", 1)[0]
    assignment = "$dir = [IO.Path]::GetDirectoryName($ChromeConfig)"
    assert assignment in repair
    safe = tmp_path / "Chrome-Acquisition"
    cfg = safe / "config.json"
    test = (
        "$ErrorActionPreference='Stop';"
        "$ChromeConfig=" + "'" + str(cfg).replace("'", "''") + "';"
        + assignment + ";"
        "if($dir -cne [IO.Path]::GetFullPath("
        "'" + str(safe).replace("'", "''") + "')){exit 3};"
        "Write-Output 'D5_PARENT_PATH_PASS'"
    )
    result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", test],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr[-500:]
    assert result.stdout.strip() == "D5_PARENT_PATH_PASS"


def test_attended_d5_cdp_wrapper_powershell_parser_on_hosted_windows():
    if os.name != "nt":
        pytest.skip("PowerShell AST parser acceptance only on Windows")
    shell = str(ca._powershell())
    source = (Path(__file__).resolve().parents[1] /
              "scripts" / "AI-Commerce-D5-Attended-CDP.ps1")
    # Parse only. Do not invoke the script, process Chrome or read private paths.
    check = (
        "$found=$null;"
        "[System.Management.Automation.Language.Parser]::ParseFile("
        "'" + str(source).replace("'", "''") +
        "',[ref]$null,[ref]$found) | Out-Null;"
        "if(@($found).Count -gt 0) {$found | Out-String | Write-Host; exit 1}"
    )
    run = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command", check],
        capture_output=True, text=True, check=False, timeout=30
    )
    assert run.returncode == 0, run.stdout + run.stderr


def test_wh01b_9444_ensure_is_exact_closed_one_shot_no_send():
    """The protected Issue ingress uses the existing verified Chrome acquisition.

    This test is a static policy preflight. Live interactive launch and ownership
    require a separate real Windows host receipt, never a source-only CI PASS.
    """
    from pathlib import Path
    workflow = (Path(__file__).resolve().parents[1] /
                ".github/workflows/issue-ingress.yml").read_text(encoding="utf-8")
    assert workflow.count("  hostops-d5-9444-ensure:") == 1
    ensure = workflow.split("  hostops-d5-9444-ensure:", 1)[1].split("\n# Personal-mode D5 bootstrap only.", 1)[0]
    assert "[HOSTOPS D5 9444 ENSURE] " in ensure
    assert '{"schema":"ai-commerce.d5.ensure9444.v1","operation":"ENSURE_OWNED_9444","parameters":{}}' in ensure
    assert "github.event_name == 'issues' && github.event.action == 'opened'" in ensure
    assert "github.event.issue.user.login == github.repository_owner" in ensure
    assert "ai-commerce-hostops" in ensure
    assert "cancel-in-progress: false" in ensure
    assert "NO_INTERACTIVE_SESSION" in ensure
    assert "DEDICATED_CONFIG_NOT_ENROLLED" in ensure
    # HostOps must use the same finite registry as native 9444 diagnostics,
    # including the existing D5-Isolated-9444-Trial slot.
    assert "ca._config_9444_registry(local, checkout)" in ensure
    assert "len(registry.present) != 1" in ensure
    assert "ca.load_environment(registry.present[0], checkout, local_app_data=local)" in ensure
    assert "AI_COMMERCE_ENSURE_9444_PRIVATE_CONFIG" not in ensure
    assert "ELEVATED" in ensure
    assert 'env.port != 9444 or env.endpoint != "http://127.0.0.1:9444"' in ensure
    assert "ca.run(env, launch=True, opt_in=True)" in ensure
    assert "CDP_9444_LAUNCHED" in ensure and "CDP_9444_REUSED" in ensure
    assert "wake_sent=$false" in ensure
    assert "effect_state=$effectState" in ensure
    assert "UNKNOWN_EFFECT" in ensure
    assert "NoProfile" not in ensure  # no arbitrary PowerShell dispatch
    assert "--user-data-dir=" not in ensure  # source-owned private config only


@pytest.mark.parametrize("states, expected_started, count", [
    ([("OWNED", 123)], False, 0),
    ([("ABSENT", None), ("OWNED", 500)], True, 1),
])
def test_wh01b_real_port_9444_reuse_or_launch_once(
        monkeypatch, tmp_path, states, expected_started, count):
    """The EXISTING production acquisition implements the fixed 9444 ensure.

    Synthetic Windows inventory: existing owned browser -> reuse with no
    process; independently absent browser -> exactly one launch; no UI/Send.
    """
    config, repo, home, data = fixture(tmp_path)
    data["cdp_endpoint"] = "http://127.0.0.1:9444"
    config.write_text(json.dumps(data), encoding="utf-8")
    env = read(config, repo, home)
    assert env.port == 9444
    spawns, handshake = _fake_windows_run(monkeypatch, states=states)
    receipt = ca.run(env, launch=True, opt_in=True)
    assert receipt == {
        "status": "READY_ATTACH", "cdp_verified": True,
        "browser_accessed": True, "launched": expected_started
    }
    assert handshake == [9444]
    assert len(spawns) == count


def test_wh01b_9444_profile_lock_disallows_second_browser(
        monkeypatch, tmp_path):
    config, repo, home, data = fixture(tmp_path)
    data["cdp_endpoint"] = "http://127.0.0.1:9444"
    config.write_text(json.dumps(data), encoding="utf-8")
    env = read(config, repo, home)
    spawns, handshake = _fake_windows_run(
        monkeypatch, states=[("ABSENT", None)])
    (env.user_data_dir / "SingletonLock").write_text("owned")
    with pytest.raises(ca.AcquisitionBlocked, match="PROFILE_LOCKED"):
        ca.run(env, launch=True, opt_in=True)
    assert not spawns and not handshake


# WH-01B enrollment tests are SOURCE ONLY. All Windows identities, signatures,
# inventories and ACLs below are synthetic; no native custody is established.
_OPERATOR_SID = "S-1-5-21-1-2-3-1001"
_REAL_NATIVE_ENROLLMENT = ca._NativeEnrollment


def enrollment_fixture(monkeypatch, tmp_path):
    import types
    from ai_commerce.remote import local_completion_handoff, local_wake_entry
    config, repo, home, data = fixture(tmp_path)
    config.unlink()
    config = home / "AI-Commerce" / "Chrome-Acquisition" / "config.json"
    data.update(cdp_endpoint="http://127.0.0.1:9444", allow_launch=False)
    env = ca._environment_from_value(data, config, repo, local_app_data=home)
    snapshot = read_inventory(env)
    snapshot["listeners"][0]["LocalPort"] = 9444
    snapshot["processes"][0].update(
        OwnerSid=_OPERATOR_SID, CreationDate="2026-11-14T01:00:00Z",
        CommandLine=json.dumps(env.command()))
    events = []
    monkeypatch.setattr(ca, "os", types.SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(ca, "sys", types.SimpleNamespace(
        stdin=types.SimpleNamespace(isatty=lambda: True)))
    monkeypatch.setattr(ca, "_native_local_app_data", lambda: home)
    monkeypatch.setattr(ca, "_interactive_session", lambda: 1)
    monkeypatch.setattr(local_wake_entry, "_windows_process_sid", lambda: _OPERATOR_SID)
    monkeypatch.setattr(local_completion_handoff, "_private_identity", lambda path: _OPERATOR_SID)
    monkeypatch.setattr(ca, "_commandline_argv", json.loads)
    def query(port):
        assert port == 9444
        events.append("inventory")
        return snapshot
    monkeypatch.setattr(ca, "_query_windows", query)
    monkeypatch.setattr(ca, "_verify_google_chrome", lambda env: events.append("signature"))
    def forbidden(*args, **kwargs):
        pytest.fail("Enrollment must not launch, attach, read HTTP/CDP or run real subprocesses")
    for name in ("run", "_probe_cdp", "verify_playwright_attach", "build_opener"):
        monkeypatch.setattr(ca, name, forbidden)
    monkeypatch.setattr(ca.subprocess, "run", forbidden)
    monkeypatch.setattr(ca.subprocess, "Popen", forbidden)

    class SyntheticNative:
        """Offline transaction double; deliberately establishes no native custody."""
        instances = []
        def __init__(self, env, local, session, sid, identity):
            assert (local, session, sid) == (home, 1, _OPERATOR_SID)
            self.env, self.identity = env, identity
            self.effect_possible = False
            self.operations = []
            self.instances.append(self)
        def __enter__(self):
            self.operations.append("pin")
            if self.env.config_path.parent.exists():
                raise ca._EnrollmentHold("ENROLLMENT_RESERVATION_EXISTS")
            return self
        def validate(self):
            self.operations.append("validate")
        def prove_marker(self, path):
            return False
        def create_and_flush(self, payload):
            assert 1 <= len(payload) <= 8192
            self.operations.append("create")
            self.effect_possible = True
            self.env.config_path.parent.mkdir()
            with self.env.config_path.open("xb") as stream:
                stream.write(payload)
            self.operations.append("flush")
        def readback(self, payload):
            self.operations.append("readback")
            assert self.env.config_path.read_bytes() == payload
        def __exit__(self, *args):
            self.operations.append("close")
    monkeypatch.setattr(ca, "_NativeEnrollment", SyntheticNative)
    return env, repo, home, snapshot, events


def assert_enrollment_hold(result, code, *, assessed=False):
    assert result == {"status": "HOLD", "code": code, "candidate_assessed": assessed,
                      "enrolled": False, "allow_launch": False, "browser_accessed": False,
                      "launched": False, "chat_identity_proven": False, "send_authorized": False}


def test_wh01b_enrollment_assesses_private_candidate_but_never_writes(monkeypatch, tmp_path, capsys):
    env, repo, home, snapshot, events = enrollment_fixture(monkeypatch, tmp_path)
    before = set(home.rglob("*"))
    def no_open(*args, **kwargs):
        pytest.fail("Enrollment assessment must not open or create files")
    monkeypatch.setattr(Path, "open", no_open)
    for _ in range(2):  # Idempotent assessment never enrolls or changes launch policy.
        result = ca.assess_existing_9444(repo)
        assert_enrollment_hold(result, "NATIVE_ATOMIC_ENROLLMENT_REQUIRED", assessed=True)
    assert events == ["inventory", "signature", "inventory", "signature"] * 2
    assert not env.config_path.exists() and set(home.rglob("*")) == before
    assert capsys.readouterr().out == ""
    public = json.dumps(result)
    assert str(home) not in public and _OPERATOR_SID not in public
    assert "CreationDate" not in public and "ProcessId" not in public


def test_wh01b_enrollment_candidate_reuses_ensure_closed_schema(monkeypatch, tmp_path):
    env, repo, home, snapshot, _ = enrollment_fixture(monkeypatch, tmp_path)
    values = []
    original = ca._environment_from_value
    def validate(value, *args, **kwargs):
        values.append(value)
        return original(value, *args, **kwargs)
    monkeypatch.setattr(ca, "_environment_from_value", validate)
    assert_enrollment_hold(ca.assess_existing_9444(repo), "NATIVE_ATOMIC_ENROLLMENT_REQUIRED", assessed=True)
    expected = {"version": 1, "executable": str(env.executable),
                "user_data_dir": str(env.user_data_dir), "profile_directory": "Default",
                "cdp_endpoint": "http://127.0.0.1:9444", "exclusive_user_data": True,
                "allow_launch": False}
    assert values == [expected, expected]
    assert env.config_path == home / "AI-Commerce" / "Chrome-Acquisition" / "config.json"
    # Only a synthetic test writes a config; the production assessment never does.
    env.config_path.parent.mkdir()
    env.config_path.write_text(json.dumps(expected), encoding="utf-8")
    loaded = ca.load_environment(env.config_path, repo, local_app_data=home)
    assert loaded == env and loaded.allow_launch is False
    assert ca.evaluate(loaded, snapshot, session_id=1, expected_sid=_OPERATOR_SID,
                       parse=json.loads) == ("OWNED", 123)
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), "ENROLLMENT_CONFIG_EXISTS")


@pytest.mark.parametrize("opt_in", [False, None, 1, "true"])
def test_wh01b_enrollment_disabled_by_default(monkeypatch, tmp_path, opt_in):
    _, repo, _, _, events = enrollment_fixture(monkeypatch, tmp_path)
    assert_enrollment_hold(ca.enroll_existing_9444(repo), "ENROLLMENT_OPT_IN_REQUIRED")
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=opt_in), "ENROLLMENT_OPT_IN_REQUIRED")
    assert events == []


@pytest.mark.parametrize("gate", ["non_windows", "non_interactive", "session_zero", "elevated",
                                  "github_actions", "github_event", "github_run"])
def test_wh01b_enrollment_requires_independent_local_operator(monkeypatch, tmp_path, gate):
    _, repo, _, _, events = enrollment_fixture(monkeypatch, tmp_path)
    expected = "WINDOWS_INTERACTIVE_REQUIRED"
    if gate == "non_windows":
        ca.os.name = "posix"
    elif gate == "non_interactive":
        ca.sys.stdin.isatty = lambda: False
    elif gate == "session_zero":
        monkeypatch.setattr(ca, "_interactive_session", lambda: 0)
        expected = "ENROLLMENT_IDENTITY_UNPROVEN"
    elif gate == "elevated":
        def elevated():
            raise ca.AcquisitionBlocked("ELEVATED_CHROME_DISALLOWED")
        monkeypatch.setattr(ca, "_interactive_session", elevated)
        expected = "ELEVATED_CHROME_DISALLOWED"
    else:
        key = {"github_actions": "GITHUB_ACTIONS", "github_event": "GITHUB_EVENT_PATH",
               "github_run": "GITHUB_RUN_ID"}[gate]
        ca.os.environ[key] = "private-runner-value"
        expected = "LOCAL_OPERATOR_ONLY"
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), expected)
    assert not events


@pytest.mark.parametrize("case,code", [
    ("off", "FIRST_SUPERVISED_ENROLLMENT_REQUIRED"),
    ("no_chrome", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("other_process", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("duplicate_listener", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("not_loopback", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("listener_9333", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("listener_9222", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("command_9333", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("command_9222", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("duplicate_port", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("split_port", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("duplicate_profile_switch", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("duplicate_pid", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("another_9444_profile", "ENROLLMENT_CANDIDATE_UNPROVEN"),
    ("duplicate_profile", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("wrong_sid", "ENROLLMENT_IDENTITY_UNPROVEN"),
    ("wrong_session", "ENROLLMENT_IDENTITY_UNPROVEN"),
    ("missing_creation", "ENROLLMENT_IDENTITY_UNPROVEN"),
    ("forged_executable", "BROWSER_OWNERSHIP_UNPROVEN"),
])
def test_wh01b_enrollment_rejects_ambiguous_or_foreign_browser(monkeypatch, tmp_path, case, code):
    env, repo, _, snapshot, events = enrollment_fixture(monkeypatch, tmp_path)
    proc, row = snapshot["processes"][0], snapshot["listeners"][0]
    command = env.command()
    if case == "off":
        snapshot.update(listeners=[], processes=[])
    elif case == "no_chrome":
        snapshot["processes"] = []
    elif case == "other_process":
        row["OwningProcess"] = 999
    elif case == "duplicate_listener":
        snapshot["listeners"].append(dict(row))
    elif case == "not_loopback":
        row["LocalAddress"] = "0.0.0.0"
    elif case.startswith("listener_"):
        row["LocalPort"] = int(case.split("_")[1])
    elif case.startswith("command_"):
        command = [a.replace("--remote-debugging-port=9444", "--remote-debugging-port=" +
                             case.split("_")[1]) for a in command]
    elif case == "duplicate_port":
        command += ["--remote-debugging-port=9444"]
    elif case == "split_port":
        command += ["--remote-debugging-port", "9444"]
    elif case == "duplicate_profile_switch":
        command += ["--profile-directory=Default"]
    elif case == "duplicate_pid":
        snapshot["processes"].append(dict(proc))
    elif case in {"another_9444_profile", "duplicate_profile"}:
        other = command.copy()
        if case == "another_9444_profile":
            other = [a.replace(str(env.user_data_dir), str(env.user_data_dir.parent / "Other")) for a in other]
        else:
            other = [a.replace("--remote-debugging-port=9444", "--remote-debugging-port=9333") for a in other]
        snapshot["processes"].append({**proc, "ProcessId": 456, "CommandLine": json.dumps(other)})
    elif case == "wrong_sid":
        proc["OwnerSid"] = "S-1-5-21-1-2-3-1002"
    elif case == "wrong_session":
        proc["SessionId"] = 2
    elif case == "missing_creation":
        proc["CreationDate"] = None
    elif case == "forged_executable":
        fake = tmp_path / "forged" / "chrome.exe"
        fake.parent.mkdir()
        fake.write_bytes(b"forged")
        proc["ExecutablePath"] = str(fake)
    proc["CommandLine"] = json.dumps(command)
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), code)
    assert events == ["inventory"]
    assert not ca._NativeEnrollment.instances and not env.config_path.parent.exists()


@pytest.mark.parametrize("relative", [
    "Chrome-Acquisition/config.json", "D5-Isolated-9444-Trial/config.json",
    "WakeHub/config.json", "WakeHub-9444/config.json", "chrome.json", "chrome-acquisition.json",
])
def test_wh01b_enrollment_refuses_any_existing_candidate(monkeypatch, tmp_path, relative):
    _, repo, home, _, events = enrollment_fixture(monkeypatch, tmp_path)
    existing = home / "AI-Commerce" / relative
    existing.parent.mkdir(exist_ok=True)
    existing.write_bytes(b"existing private content")
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), "ENROLLMENT_CONFIG_EXISTS")
    assert existing.read_bytes() == b"existing private content" and events == []


def test_wh01b_enrollment_refuses_old_config_duplicates(monkeypatch, tmp_path):
    _, repo, home, _, events = enrollment_fixture(monkeypatch, tmp_path)
    for name in ("chrome.json", "chrome-acquisition.json"):
        (home / "AI-Commerce" / name).write_bytes(b"old config")
    assert_enrollment_hold(ca.assess_existing_9444(repo), "ENROLLMENT_CONFIG_EXISTS")
    assert not events


@pytest.mark.parametrize("location", ["config", "private_root", "profile", "executable"])
@pytest.mark.parametrize("link", ["symlink", "junction"])
def test_wh01b_enrollment_refuses_symlink_or_junction_paths(monkeypatch, tmp_path, location, link):
    import stat
    import types
    env, repo, home, _, _ = enrollment_fixture(monkeypatch, tmp_path)
    target = {"config": env.config_path, "private_root": home / "AI-Commerce",
              "profile": env.user_data_dir, "executable": env.executable}[location]
    original = Path.lstat
    def lstat(path, *args, **kwargs):
        if path == target:
            return types.SimpleNamespace(st_file_attributes=0x400,
                st_mode=stat.S_IFLNK if link == "symlink" else stat.S_IFDIR)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "lstat", lstat)
    result = ca.assess_existing_9444(repo)
    assert result["candidate_assessed"] is False and result["enrolled"] is False
    assert result["code"] in {"ENROLLMENT_PATH_UNSAFE", "CHROME_PATH_INVALID"}


def test_wh01b_enrollment_does_not_select_another_chrome_port(monkeypatch, tmp_path):
    env, repo, home, snapshot, _ = enrollment_fixture(monkeypatch, tmp_path)
    other_directory = home / "Google" / "Chrome" / "User Data"
    other_directory.mkdir(parents=True)
    other_command = [a.replace(str(env.user_data_dir), str(other_directory)).replace(
        "--remote-debugging-port=9444", "--remote-debugging-port=9222") for a in env.command()]
    snapshot["processes"].append({**snapshot["processes"][0], "ProcessId": 456,
                                  "CommandLine": json.dumps(other_command)})
    assert_enrollment_hold(ca.assess_existing_9444(repo), "NATIVE_ATOMIC_ENROLLMENT_REQUIRED", assessed=True)


def test_wh01b_enrollment_environment_cannot_supply_operator_or_private_root(monkeypatch, tmp_path):
    _, repo, _, _, _ = enrollment_fixture(monkeypatch, tmp_path)
    ca.os.environ.update(LOCALAPPDATA=str(tmp_path / "foreign"), USERNAME="forged-owner",
                         AI_COMMERCE_OPERATOR_SID="S-1-5-21-1-2-3-1002")
    assert_enrollment_hold(ca.assess_existing_9444(repo), "NATIVE_ATOMIC_ENROLLMENT_REQUIRED", assessed=True)


@pytest.mark.parametrize("project", ["Google/Chrome/User Data", "Other-Project/Profile"])
def test_wh01b_enrollment_refuses_default_google_and_foreign_project(monkeypatch, tmp_path, project):
    env, repo, home, snapshot, _ = enrollment_fixture(monkeypatch, tmp_path)
    directory = home / project
    (directory / "Default").mkdir(parents=True)
    snapshot["processes"][0]["CommandLine"] = json.dumps(
        [a.replace(str(env.user_data_dir), str(directory)) for a in env.command()])
    assert_enrollment_hold(ca.assess_existing_9444(repo), "PROFILE_NOT_DEDICATED")


@pytest.mark.parametrize("guard", ["unsigned", "inaccessible", "unsafe_acl", "profile_lock", "unknown"])
def test_wh01b_enrollment_stops_on_signature_custody_or_unknown(monkeypatch, tmp_path, guard):
    from ai_commerce.remote import local_completion_handoff
    env, repo, _, _, events = enrollment_fixture(monkeypatch, tmp_path)
    expected = "CHROME_EXECUTABLE_UNTRUSTED"
    if guard in {"unsigned", "inaccessible"}:
        def unsigned(env):
            raise ca.AcquisitionBlocked("CHROME_EXECUTABLE_UNTRUSTED")
        monkeypatch.setattr(ca, "_verify_google_chrome", unsigned)
    elif guard == "unsafe_acl":
        def acl(path):
            raise local_completion_handoff.HandoffBlocked("PRIVATE_SID_OR_PATH_MUST_NOT_ESCAPE")
        monkeypatch.setattr(local_completion_handoff, "_private_identity", acl)
        expected = "OPERATOR_OWNERSHIP_UNPROVEN"
    elif guard == "profile_lock":
        (env.user_data_dir / "SingletonLock").write_bytes(b"unproven owner")
        expected = "ENROLLMENT_PROFILE_LOCK_UNPROVEN"
    else:
        def unknown(port):
            raise RuntimeError("PRIVATE_PATH_SESSION_SID")
        monkeypatch.setattr(ca, "_query_windows", unknown)
        expected = "ENROLLMENT_ASSESSMENT_UNKNOWN"
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), expected)
    assert len(events) <= 1  # No retry of an unavailable or unknown observation.


@pytest.mark.parametrize("change", ["pid_reuse", "new_pid", "stale_listener", "new_config", "dropped_permissions", "token"])
@pytest.mark.parametrize("enroll", [False, True])
def test_wh01b_enrollment_rechecks_without_replay(monkeypatch, tmp_path, change, enroll):
    from copy import deepcopy
    from ai_commerce.remote import local_completion_handoff, local_wake_entry
    env, repo, _, snapshot, events = enrollment_fixture(monkeypatch, tmp_path)
    current = deepcopy(snapshot)
    expected = "ENROLLMENT_OBSERVATION_CHANGED"
    if change == "pid_reuse":
        current["processes"][0]["CreationDate"] = "2026-11-14T02:00:00Z"
    elif change == "new_pid":
        current["processes"][0]["ProcessId"] = 789
        current["listeners"][0]["OwningProcess"] = 789
    elif change == "stale_listener":
        current["processes"] = []
        expected = "ENROLLMENT_CANDIDATE_UNPROVEN"
    def query(port):
        assert port == 9444
        events.append("inventory")
        return snapshot if events.count("inventory") == 1 else current
    monkeypatch.setattr(ca, "_query_windows", query)
    def signature(env):
        events.append("signature")
        if change == "new_config":
            env.config_path.parent.mkdir()
            env.config_path.write_bytes(b"concurrent private config")
        elif change == "dropped_permissions":
            def dropped(path):
                raise local_completion_handoff.HandoffBlocked("PERMISSIONS_DROPPED")
            monkeypatch.setattr(local_completion_handoff, "_private_identity", dropped)
        elif change == "token":
            monkeypatch.setattr(local_wake_entry, "_windows_process_sid", lambda: "S-1-5-21-1-2-3-1002")
    monkeypatch.setattr(ca, "_verify_google_chrome", signature)
    if change == "new_config":
        expected = "ENROLLMENT_CONFIG_EXISTS"
    elif change == "dropped_permissions":
        expected = "OPERATOR_OWNERSHIP_UNPROVEN"
    result = ca.enroll_existing_9444(repo, opt_in=True) if enroll else ca.assess_existing_9444(repo)
    assert_enrollment_hold(result, expected)
    assert events.count("inventory") <= 2
    if change == "new_config":
        assert env.config_path.read_bytes() == b"concurrent private config"


def test_wh01b_enrollment_sanitizes_untrusted_diagnostic(monkeypatch, tmp_path, capsys):
    _, repo, _, _, _ = enrollment_fixture(monkeypatch, tmp_path)
    def unknown(port):
        raise ca.AcquisitionBlocked("PRIVATE_PATH_SESSION_SID")
    monkeypatch.setattr(ca, "_query_windows", unknown)
    assert_enrollment_hold(ca.assess_existing_9444(repo), "ENROLLMENT_ASSESSMENT_UNKNOWN")
    assert capsys.readouterr().out == ""


def test_wh01b_enrollment_cli_no_input_selected_config_and_no_launch(monkeypatch, tmp_path, capsys):
    env, repo, _, _, events = enrollment_fixture(monkeypatch, tmp_path)
    assert ca.main(["enroll-existing-9444", "--checkout", str(repo)]) == 2
    assert_enrollment_hold(json.loads(capsys.readouterr().out), "ENROLLMENT_OPT_IN_REQUIRED")
    assert not events
    assert ca.main(["assess-existing-9444", "--checkout", str(repo)]) == 2
    assert_enrollment_hold(json.loads(capsys.readouterr().out), "NATIVE_ATOMIC_ENROLLMENT_REQUIRED", assessed=True)
    events.clear()
    with pytest.raises(SystemExit) as error:
        ca.main(["enroll-existing-9444", "--checkout", str(repo), "--config", str(env.config_path), "--opt-in"])
    assert error.value.code == 2 and events == []


def assert_enrollment_unknown(result):
    expected = ca._enrollment_hold("ENROLLMENT_ASSESSMENT_UNKNOWN", assessed=True)
    expected.update(status="UNKNOWN_EFFECT", code="UNKNOWN_EFFECT")
    assert result == expected


def test_wh01b_atomic_enrollment_source_only_positive(monkeypatch, tmp_path, capsys):
    env, repo, home, _, events = enrollment_fixture(monkeypatch, tmp_path)
    result = ca.enroll_existing_9444(repo, opt_in=True)
    expected = ca._enrollment_hold("NATIVE_ATOMIC_ENROLLMENT_REQUIRED", assessed=True)
    expected.update(status="ENROLLED", code="CONFIG_VERIFIED_CREATED", enrolled=True)
    assert result == expected
    assert events == ["inventory", "signature"] * 3
    transaction, = ca._NativeEnrollment.instances
    assert transaction.operations == ["pin", "validate", "create", "flush", "readback",
                                       "validate", "readback", "close"]
    payload = json.loads(env.config_path.read_bytes())
    assert payload == {"version": 1, "executable": str(env.executable),
        "user_data_dir": str(env.user_data_dir), "profile_directory": "Default",
        "cdp_endpoint": "http://127.0.0.1:9444", "exclusive_user_data": True, "allow_launch": False}
    assert ca.load_environment(env.config_path, repo, local_app_data=home) == env
    public = json.dumps(result)
    for private in (str(home), str(env.executable), _OPERATOR_SID, "123", "webSocket", "account"):
        assert private not in public
    assert capsys.readouterr().out == ""
    before = env.config_path.read_bytes()
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), "ENROLLMENT_CONFIG_EXISTS")
    assert len(ca._NativeEnrollment.instances) == 1 and env.config_path.read_bytes() == before


def test_wh01b_atomic_enrollment_cli_success_is_explicit(monkeypatch, tmp_path, capsys):
    _, repo, _, _, _ = enrollment_fixture(monkeypatch, tmp_path)
    assert ca.main(["enroll-existing-9444", "--checkout", str(repo), "--opt-in"]) == 0
    assert json.loads(capsys.readouterr().out)["code"] == "CONFIG_VERIFIED_CREATED"


def test_wh01b_atomic_enrollment_unavailable_native_api_holds(monkeypatch, tmp_path):
    env, repo, _, _, _ = enrollment_fixture(monkeypatch, tmp_path)
    def unavailable(*args):
        raise ca._EnrollmentHold("NATIVE_HANDLE_RELATIVE_UNAVAILABLE")
    monkeypatch.setattr(ca, "_NativeEnrollment", unavailable)
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), "NATIVE_HANDLE_RELATIVE_UNAVAILABLE")
    assert not env.config_path.parent.exists()


@pytest.mark.parametrize("marker", ca._MARKERS)
@pytest.mark.parametrize("holder", ["same", "none", "foreign", "shared", "stale"])
def test_wh01b_atomic_enrollment_requires_positive_live_marker_holder(monkeypatch, tmp_path, marker, holder):
    env, repo, _, _, _ = enrollment_fixture(monkeypatch, tmp_path)
    lock = env.user_data_dir / marker
    lock.write_bytes(b"opaque; never parsed for PID")
    observations = []
    def prove(self, path):
        observations.append(path)
        return holder == "same"  # Native RM/token/creation-time seam, not marker contents.
    monkeypatch.setattr(ca._NativeEnrollment, "prove_marker", prove)
    result = ca.enroll_existing_9444(repo, opt_in=True)
    if holder == "same":
        assert result["code"] == "CONFIG_VERIFIED_CREATED" and observations == [lock] * 3
    else:
        assert_enrollment_hold(result, "ENROLLMENT_PROFILE_LOCK_UNPROVEN")
        assert observations == [lock] and not env.config_path.parent.exists()
    assert lock.read_bytes() == b"opaque; never parsed for PID"


@pytest.mark.parametrize("stage", ["reservation", "write", "flush", "readback", "acl", "close", "interrupted"])
def test_wh01b_atomic_enrollment_uncertain_storage_never_retries_or_cleans(monkeypatch, tmp_path, stage):
    env, repo, _, _, _ = enrollment_fixture(monkeypatch, tmp_path)
    native = ca._NativeEnrollment
    create = native.create_and_flush
    readback = native.readback
    def fail(self, payload):
        if stage == "reservation":
            self.effect_possible = True
            env.config_path.parent.mkdir()
            raise OSError("private reservation error")
        create(self, payload)
        if stage in {"write", "flush"}:
            raise OSError("private storage error")
        if stage == "interrupted":
            raise KeyboardInterrupt
    def fail_readback(self, payload):
        if stage in {"readback", "acl"}:
            raise OSError("private readback/ACL error")
        readback(self, payload)
    monkeypatch.setattr(native, "create_and_flush", fail)
    monkeypatch.setattr(native, "readback", fail_readback)
    if stage == "close":
        def close(self, *args):
            raise OSError("private close error")
        monkeypatch.setattr(native, "__exit__", close)
    assert_enrollment_unknown(ca.enroll_existing_9444(repo, opt_in=True))
    assert env.config_path.parent.is_dir()
    before = env.config_path.read_bytes() if env.config_path.exists() else None
    again = ca.enroll_existing_9444(repo, opt_in=True)
    assert again["status"] == "HOLD" and again["code"] in {
        "ENROLLMENT_CONFIG_EXISTS", "ENROLLMENT_RESERVATION_EXISTS"}
    assert before == (env.config_path.read_bytes() if env.config_path.exists() else None)
    assert sum(tx.operations.count("create") for tx in native.instances) <= 1


@pytest.mark.parametrize("change", ["pid_reuse", "pid", "listener", "sid", "session", "command", "token", "signature"])
def test_wh01b_atomic_enrollment_post_write_divergence_is_unknown(monkeypatch, tmp_path, change):
    from copy import deepcopy
    from ai_commerce.remote import local_wake_entry
    env, repo, _, snapshot, events = enrollment_fixture(monkeypatch, tmp_path)
    original = ca._NativeEnrollment.create_and_flush
    def mutate(self, payload):
        original(self, payload)
        other = deepcopy(snapshot)
        proc = other["processes"][0]
        if change == "pid_reuse":
            proc["CreationDate"] = "2026-11-14T02:00:00Z"
        elif change == "pid":
            proc["ProcessId"] = other["listeners"][0]["OwningProcess"] = 456
        elif change == "listener":
            other["listeners"] = []
        elif change == "sid":
            proc["OwnerSid"] = "S-1-5-21-1-2-3-1002"
        elif change == "session":
            proc["SessionId"] = 2
        elif change == "command":
            proc["CommandLine"] = json.dumps(env.command() + ["--no-sandbox"])
        elif change == "token":
            monkeypatch.setattr(local_wake_entry, "_windows_process_sid", lambda: "S-1-5-21-1-2-3-1002")
        elif change == "signature":
            def unsigned(env):
                raise ca.AcquisitionBlocked("CHROME_EXECUTABLE_UNTRUSTED")
            monkeypatch.setattr(ca, "_verify_google_chrome", unsigned)
        def query(port):
            assert port == 9444
            events.append("inventory")
            return other
        monkeypatch.setattr(ca, "_query_windows", query)
    monkeypatch.setattr(ca._NativeEnrollment, "create_and_flush", mutate)
    assert_enrollment_unknown(ca.enroll_existing_9444(repo, opt_in=True))
    assert env.config_path.is_file()
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), "ENROLLMENT_CONFIG_EXISTS")


@pytest.mark.parametrize("switch", ["--no-sandbox", "--remote-allow-origins=*", "https://chatgpt.com/",
                                   "--remote-debugging-pipe", "--profile-directory=Other"])
def test_wh01b_atomic_enrollment_disallows_unregistered_switches(monkeypatch, tmp_path, switch):
    env, repo, _, snapshot, _ = enrollment_fixture(monkeypatch, tmp_path)
    snapshot["processes"][0]["CommandLine"] = json.dumps(env.command() + [switch])
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), "ENROLLMENT_CANDIDATE_UNPROVEN")
    assert not ca._NativeEnrollment.instances and not env.config_path.parent.exists()


def test_wh01b_atomic_enrollment_native_prewrite_guard_has_no_effect(monkeypatch, tmp_path):
    env, repo, _, _, _ = enrollment_fixture(monkeypatch, tmp_path)
    def validate(self):
        raise ca._EnrollmentHold("ENROLLMENT_NATIVE_CUSTODY_UNPROVEN")
    monkeypatch.setattr(ca._NativeEnrollment, "validate", validate)
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), "ENROLLMENT_NATIVE_CUSTODY_UNPROVEN")
    assert not env.config_path.parent.exists()


def test_wh01b_atomic_enrollment_reservation_race_is_create_new(monkeypatch, tmp_path):
    env, repo, _, _, _ = enrollment_fixture(monkeypatch, tmp_path)
    def race(self, payload):
        env.config_path.parent.mkdir()
        env.config_path.write_bytes(b"other writer")
        raise ca._EnrollmentHold("ENROLLMENT_CONFIG_EXISTS")
    monkeypatch.setattr(ca._NativeEnrollment, "create_and_flush", race)
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), "ENROLLMENT_CONFIG_EXISTS")
    assert env.config_path.read_bytes() == b"other writer"


def test_wh01b_native_timestamp_preserves_100ns_and_offset():
    assert ca._creation_ticks("1601-01-01T00:00:00.0000001Z") == 1
    assert ca._creation_ticks("2026-11-14T01:00:00.1234567Z") == ca._creation_ticks("2026-11-14T08:00:00.1234567+07:00")
    with pytest.raises(ca._EnrollmentHold, match="ENROLLMENT_IDENTITY_UNPROVEN"):
        ca._creation_ticks("unproven timestamp")


def offline_native(monkeypatch):
    """Bind real ctypes structures exclusively to offline function doubles."""
    import ctypes as c
    class Function:
        def __init__(self): self.handler = lambda *args: 1
        def __call__(self, *args):
            return self.handler(*args)
    class Library:
        def __getattr__(self, name):
            value = Function()
            setattr(self, name, value)
            return value
    monkeypatch.setattr(c, "WinDLL", lambda *a, **k: Library(), raising=False)
    return _REAL_NATIVE_ENROLLMENT(None, None, 1, _OPERATOR_SID, None)


def test_wh01b_native_create_uses_relative_no_reparse_protected_create_new(monkeypatch):
    """Inspect the real syscall boundary with fake DLLs; no Windows effects in CI."""
    tx = offline_native(monkeypatch)
    c = tx.c
    calls = []
    def create(*args):
        attrs = args[2]._obj
        calls.append((attrs.RootDirectory, attrs.SecurityDescriptor, attrs.Attributes,
                      attrs.ObjectName.contents.Length, args[6:9]))
        args[0]._obj.value = 101
        args[3]._obj.Information = 2
        return 0
    tx.n.NtCreateFile.handler = create
    tx.descriptor = c.c_void_p(321)
    tx._info = lambda *args: (1, 0, 2, 0, 0)
    handle = tx._relative(99, "config.json", directory=False, create=True, write=True)
    assert handle.value == 101 and tx.effect_possible is True
    assert calls == [(99, 321, 0x1040, len("config.json") * 2, (1, 2, 0x200060))]


def test_legacy_health_marker_traverses_with_metadata_access(monkeypatch):
    tx = offline_native(monkeypatch)
    calls = []

    def open_existing(*args):
        attrs = args[2]._obj
        calls.append((args[1], attrs.SecurityDescriptor, attrs.Attributes, args[6:9]))
        args[0]._obj.value = 101
        return 0

    tx.n.NtCreateFile.handler = open_existing
    tx._info = lambda *args: (1, 0, 2, 0, 0)
    tx.k.GetDriveTypeW.handler = lambda _: 3
    tx.k.CreateFileW.handler = lambda *args: 99
    tx.pinned = []
    path = PureWindowsPath("C:/fixture/lockfile")
    handle = tx._pin_path(path, directory=False, marker_observation=True)
    assert handle.value == 101 and tx.effect_possible is False
    assert calls == [(0x120080, None, 0x1040, (3, 1, 0x200021)),
                     (0x120080, None, 0x1040, (3, 1, 0x200060))]


@pytest.mark.parametrize("kind", ["reparse", "hardlink", "wrong_type", "non_disk", "unavailable"])
def test_wh01b_native_handle_rejects_unsafe_file_identity(monkeypatch, kind):
    tx = offline_native(monkeypatch)
    def info(handle, pointer):
        value = pointer._obj
        value.Attributes = 0x400 if kind == "reparse" else 0x10 if kind == "wrong_type" else 0
        value.Links = 2 if kind == "hardlink" else 1
        return kind != "unavailable"
    tx.k.GetFileInformationByHandle.handler = info
    tx.k.GetFileType.handler = lambda handle: 2 if kind == "non_disk" else 1
    with pytest.raises(ca._EnrollmentHold, match="ENROLLMENT_NATIVE_CUSTODY_UNPROVEN"):
        tx._info(99, False)


@pytest.mark.parametrize("kind", ["valid", "null_dacl", "foreign_owner", "inherited", "unprotected", "mask"])
def test_wh01b_native_private_acl_requires_exact_protected_owner(monkeypatch, kind):
    tx = offline_native(monkeypatch)
    c = tx.c
    def security(handle, object_type, requested, owner, group, dacl, sacl, descriptor):
        owner._obj.value, dacl._obj.value, descriptor._obj.value = 11, None if kind == "null_dacl" else 12, 13
        return 0
    def control(sd, flags, revision):
        flags._obj.value = 0 if kind == "unprotected" else 0x1000
        return 1
    def acl_info(acl, info, size, kind):
        info[0] = 1
        return 1
    header = bytes([0, 0x10 if kind == "inherited" else 0, 20, 0])
    ace = c.create_string_buffer(header + (0x120089 if kind == "mask" else 0x1F01FF).to_bytes(4, "little") + b"s" * 12)
    def get_ace(acl, index, pointer):
        pointer._obj.value = c.addressof(ace)
        return 1
    def sid(pointer):
        if pointer.value == 11 and kind == "foreign_owner":
            return "S-1-5-21-1-2-3-1002"
        return _OPERATOR_SID
    tx.a.GetSecurityInfo.handler = security
    tx.a.GetSecurityDescriptorControl.handler = control
    tx.a.GetAclInformation.handler = acl_info
    tx.a.GetAce.handler = get_ace
    tx.a.GetLengthSid.handler = lambda pointer: 12
    tx._sid_text = sid
    if kind == "valid":
        tx._acl(99, exact=True)
    else:
        with pytest.raises(ValueError):
            tx._acl(99, exact=True)


@pytest.mark.parametrize("kind", [
    "valid", "foreign_pid", "pid_reuse", "session", "shared", "none", "incomplete", "unavailable", "start_failed",
])
def test_wh01b_native_marker_restart_manager_is_exact_process_proof(monkeypatch, kind):
    tx = offline_native(monkeypatch)
    tx.identity = (123, None, None, 1, _OPERATOR_SID, "2026-11-14T01:00:00Z")
    tx.process_ticks = ca._creation_ticks(tx.identity[5])
    pinned, checked = [], []
    tx._pin_path = lambda path, **options: pinned.append((path, options))
    tx._process = lambda *, require_interactive_caller=True: checked.append(require_interactive_caller)
    tx.k.OpenProcess.handler = lambda *args: 33
    def start(session, flags, key):
        session._obj.value = 7
        return 29 if kind == "start_failed" else 0
    def listing(session, needed, count, rows, reasons):
        count._obj.value = 0 if kind in ("none", "incomplete", "unavailable") else 2 if kind == "shared" else 1
        needed._obj.value = 1 if kind == "incomplete" else count._obj.value
        rows[0].process.pid = 456 if kind == "foreign_pid" else 123
        ticks = ca._creation_ticks(tx.identity[5]) + (1 if kind == "pid_reuse" else 0)
        rows[0].process.start.dwHighDateTime = ticks >> 32
        rows[0].process.start.dwLowDateTime = ticks & 0xFFFFFFFF
        rows[0].session = 2 if kind == "session" else 1
        return 5 if kind == "unavailable" else 0
    tx.rm.RmStartSession.handler = start
    tx.rm.RmRegisterResources.handler = lambda *args: 0
    tx.rm.RmGetList.handler = listing
    path = Path("synthetic-marker")
    assert tx.prove_marker(path) is (kind == "valid")
    assert pinned == [(path, {"directory": False, "private": True})]
    assert checked == ([True] if kind in ("valid", "foreign_pid", "pid_reuse", "session") else [])
    assert not tx.handles and tx.effect_possible is False


@pytest.mark.parametrize(("kind", "hold", "safe"), [
    ("browser", None, True),
    ("unheld", None, True),
    ("self", None, True),
    ("shared_browser", None, True),
    ("competing", None, False),
    ("unverified_child", None, False),
    ("query_failed", "LEGACY_MARKER_HOLDER_UNPROVEN", None),
    ("pending", "LEGACY_MARKER_HOLDER_UNPROVEN", None),
    ("truncated", "LEGACY_MARKER_HOLDER_UNPROVEN", None),
    ("count_overflow", "LEGACY_MARKER_HOLDER_UNPROVEN", None),
    ("duplicate_pid", "LEGACY_MARKER_HOLDER_UNPROVEN", None),
    ("zero_pid", "LEGACY_MARKER_HOLDER_UNPROVEN", None),
    ("access", "LEGACY_MARKER_ACCESS_UNPROVEN", None),
    ("acl", "LEGACY_MARKER_ACL_UNPROVEN", None),
    ("replaced", "LEGACY_MARKER_ACCESS_UNPROVEN", None),
    ("process_changed", "LEGACY_MARKER_PROCESS_UNPROVEN", None),
])
def test_legacy_live_marker_checks_bounded_native_holders_when_restart_manager_is_unavailable(
        monkeypatch, kind, hold, safe):
    tx = offline_native(monkeypatch)
    tx.identity = (123, None, None, 1, _OPERATOR_SID, "2026-11-14T01:00:00Z")
    tx.k.OpenProcess.handler = lambda *args: 33
    tx.rm.RmStartSession.handler = lambda *args: pytest.fail("legacy health called Restart Manager")
    monkeypatch.setattr(ca.os, "getpid", lambda: 800)
    pins, acls, process_checks = [], [], []

    def pin(path, **options):
        assert options == {"directory": False, "marker_observation": True}
        if kind == "access":
            tx._blocked()
        pins.append(path)
        return 100 + len(pins)

    def acl(handle):
        acls.append(handle)
        if kind == "acl":
            tx._blocked()

    def process(*, require_interactive_caller):
        assert not require_interactive_caller
        process_checks.append(tx.process)
        if len(process_checks) == 2 and kind == "process_changed":
            tx._blocked()

    def query(handle, io, rows, size, info_class):
        assert (handle, info_class) == (101, 47)
        assert size == tx.c.sizeof(rows._obj)
        pids = {"unheld": (), "self": (800,), "shared_browser": (800, 123),
                "competing": (123, 456), "unverified_child": (456,),
                "duplicate_pid": (123, 123), "zero_pid": (0,)}.get(kind, (123,))
        rows._obj.count = len(rows._obj.pids) + 1 if kind == "count_overflow" else len(pids)
        rows._obj.pids[:len(pids)] = pids
        io._obj.Information = (type(rows._obj).pids.offset if kind == "truncated"
                               else type(rows._obj).pids.offset + len(pids) * tx.c.sizeof(tx.c.c_size_t))
        return {"query_failed": 0xC0000004, "pending": 0x103}.get(kind, 0)

    tx._pin_path = pin
    tx._acl = acl
    tx._process = process
    tx._info = lambda handle, _: (1, 0, handle if kind == "replaced" else 3, 0, 0)
    tx.n.NtQueryInformationFile.handler = query
    path = Path("synthetic-marker")
    if hold is None:
        assert tx.observe_marker(path) is safe
        assert pins == [path, path] and acls == [101, 102] and process_checks == [33, 33]
    else:
        with pytest.raises(ca._EnrollmentHold, match=f"^{hold}$"):
            tx.observe_marker(path)
    assert not tx.handles and tx.effect_possible is False


@pytest.mark.parametrize("kind", ["valid", "short_write", "write_error", "flush_error"])
def test_wh01b_native_write_flush_is_bounded_and_private_at_create(monkeypatch, kind):
    tx = offline_native(monkeypatch)
    payload = b'{"private":"synthetic"}\n'
    tx.root = 9
    tx.absent = lambda: None
    tx._info = lambda *args: (1, 0, 2, 0, 0)
    tx._acl = lambda handle, exact: None
    def descriptor(text, version, result, size):
        assert text == f"O:{_OPERATOR_SID}D:P(A;;FA;;;{_OPERATOR_SID})"
        result._obj.value = 77
        return 1
    def relative(parent, name, *, directory, create, write=False):
        assert create is True and tx.descriptor.value == 77
        assert (parent, name, directory, write) in {
            (9, "Chrome-Acquisition", True, False), (10, "config.json", False, True)}
        tx.effect_possible = True
        return 10 if directory else 11
    def write(handle, data, size, count, overlapped):
        assert handle == 11 and data == payload and size == len(payload)
        count._obj.value = len(payload) - (1 if kind == "short_write" else 0)
        return kind != "write_error"
    tx._relative = relative
    tx.a.ConvertStringSecurityDescriptorToSecurityDescriptorW.handler = descriptor
    tx.k.WriteFile.handler = write
    tx.k.FlushFileBuffers.handler = lambda handle: kind != "flush_error"
    if kind == "valid":
        tx.create_and_flush(payload)
    else:
        with pytest.raises(ca._EnrollmentHold):
            tx.create_and_flush(payload)
    assert tx.effect_possible


@pytest.mark.parametrize("kind", ["valid", "bytes", "file_id", "size", "read_error", "other_config"])
def test_wh01b_native_readback_independently_matches_exact_file(monkeypatch, kind):
    tx = offline_native(monkeypatch)
    payload = b"synthetic private bytes"
    tx.root, tx.directory, tx.file_identity = 9, 10, (1, 0, 2)
    tx._acl = lambda handle, exact: None
    tx._relative = lambda parent, name, **kwargs: 11 if name == "config.json" else 12 if kind == "other_config" else None
    tx._info = lambda *args: (1, 0, 3 if kind == "file_id" else 2, 0, len(payload) + (1 if kind == "size" else 0))
    def read(handle, buffer, size, count, overlapped):
        assert handle == 11 and size == 8193
        tx.c.memmove(buffer, b"x" * len(payload) if kind == "bytes" else payload, len(payload))
        count._obj.value = len(payload)
        return kind != "read_error"
    tx.k.ReadFile.handler = read
    if kind == "valid":
        tx.readback(payload)
    else:
        with pytest.raises(ca._EnrollmentHold):
            tx.readback(payload)


@pytest.mark.parametrize("kind", ["valid", "sid", "session", "elevated", "noninteractive", "unauthenticated", "deny_only"])
def test_wh01b_native_token_requires_authenticated_non_elevated_exact_owner(monkeypatch, kind):
    tx = offline_native(monkeypatch)
    c, w = tx.c, tx.w
    class Group(c.Structure):
        _fields_ = [("sid", c.c_void_p), ("flags", w.DWORD)]
    class Groups(c.Structure):
        _fields_ = [("count", w.DWORD), ("groups", Group * 2)]
    user = Group(100, 0)
    groups = Groups(2, (Group * 2)(
        Group(999 if kind == "noninteractive" else 4, 0x10 if kind == "deny_only" else 4),
        Group(999 if kind == "unauthenticated" else 11, 4)))
    values = {1: user, 2: groups, 12: w.DWORD(2 if kind == "session" else 1),
              20: w.DWORD(1 if kind == "elevated" else 0)}
    def open_token(process, access, handle):
        assert access == 8
        handle._obj.value = 99
        return 1
    def information(token, code, buffer, size, needed):
        value = values[code]
        needed._obj.value = c.sizeof(value)
        if buffer is None:
            return 0
        c.memmove(buffer, c.byref(value), c.sizeof(value))
        return 1
    tx.a.OpenProcessToken.handler = open_token
    tx.a.GetTokenInformation.handler = information
    tx._sid_text = lambda pointer: ("S-1-5-21-1-2-3-1002" if kind == "sid" else _OPERATOR_SID) if pointer == 100 else f"S-1-5-{pointer}"
    if kind == "valid":
        tx._token(33)
    else:
        with pytest.raises(ca._EnrollmentHold):
            tx._token(33)


@pytest.mark.parametrize("kind", ["valid", "exited", "pid_reuse", "image", "impersonation", "unknown_thread"])
def test_wh01b_native_process_handle_pins_live_immutable_identity(monkeypatch, tmp_path, kind):
    import types
    tx = offline_native(monkeypatch)
    c = tx.c
    last_error = [0]
    monkeypatch.setattr(c, "set_last_error", lambda value: last_error.__setitem__(0, value), raising=False)
    monkeypatch.setattr(c, "get_last_error", lambda: last_error[0], raising=False)
    tx.process = 33
    tx.env = types.SimpleNamespace(executable=tmp_path / "chrome.exe")
    tx.identity = (123, str(tx.env.executable), None, 1, _OPERATOR_SID, "2026-11-14T01:00:00Z")
    tx.process_ticks = ca._creation_ticks(tx.identity[5])
    checked = []
    tx._token = checked.append
    def thread_token(thread, access, as_self, handle):
        handle._obj.value = 44
        last_error[0] = 5 if kind == "unknown_thread" else 1008
        return kind == "impersonation"
    def times(process, created, exited, kernel, user):
        ticks = ca._creation_ticks(tx.identity[5]) + (1 if kind == "pid_reuse" else 0)
        created._obj.dwHighDateTime, created._obj.dwLowDateTime = ticks >> 32, ticks & 0xFFFFFFFF
        return 1
    def image(process, flags, value, size):
        value.value = str(tmp_path / "other.exe" if kind == "image" else tx.env.executable)
        return 1
    tx.a.OpenThreadToken.handler = thread_token
    tx.k.WaitForSingleObject.handler = lambda *args: 0 if kind == "exited" else 258
    tx.k.GetProcessTimes.handler = times
    tx.k.QueryFullProcessImageNameW.handler = image
    if kind == "valid":
        tx._process()
        assert checked == [33, 1]
    else:
        with pytest.raises(ca._EnrollmentHold):
            tx._process()
        assert not checked


# N3-A is SOURCE ONLY. These fixtures do not establish native logon readiness,
# issue launch grants, start browsers, install tasks or read any Chat content.
def logon_fixture(monkeypatch, tmp_path, *, enrolled=True, allow_launch=False, running=False):
    env, repo, home, snapshot, events = enrollment_fixture(monkeypatch, tmp_path)
    env = ca.replace(env, allow_launch=allow_launch)
    if enrolled:
        env.config_path.parent.mkdir()
        env.config_path.write_text(json.dumps({
            "version": 1, "executable": str(env.executable),
            "user_data_dir": str(env.user_data_dir), "profile_directory": env.profile_directory,
            "cdp_endpoint": env.endpoint, "exclusive_user_data": True,
            "allow_launch": allow_launch,
        }), encoding="utf-8")
    if not running:
        snapshot.update(listeners=[], processes=[])
    return env, repo, home, snapshot, events


def assert_logon_hold(result, code):
    assert result == {
        "status": "UNKNOWN_EFFECT" if code == "UNKNOWN_EFFECT" else "HOLD",
        "code": code, "scope": "SOURCE_ONLY_ADVISORY",
        "native_adapter": "BLOCKED_NOT_DEPLOYED", "launch_authorized": False,
        "launched": False, "browser_accessed": False,
        "chat_identity_proven": False, "send_authorized": False,
    }


@pytest.mark.parametrize("enrolled,allow_launch,running,code", [
    (False, False, False, "FIRST_SUPERVISED_ENROLLMENT_REQUIRED"),
    (False, False, True, "UNTRUSTED_OWNER"),
    (True, False, False, "LAUNCH_GRANT_REQUIRED"),
    (True, True, False, "BLOCKED_NOT_DEPLOYED"),
    (True, False, True, "REUSE_ONLY"),
    (True, True, True, "REUSE_ONLY"),
])
def test_n3a_logon_decisions_are_advisory_without_mutation(
        monkeypatch, tmp_path, capsys, enrolled, allow_launch, running, code):
    env, repo, home, _, events = logon_fixture(monkeypatch, tmp_path,
        enrolled=enrolled, allow_launch=allow_launch, running=running)
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    for _ in range(2):  # Repeated logon never repairs, enrolls, starts or attaches.
        assert_logon_hold(ca.assess_logon_9444(repo), code)
    assert events.count("inventory") == 4
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before
    assert not ca._NativeEnrollment.instances
    if enrolled:
        assert json.loads(env.config_path.read_text())["allow_launch"] is allow_launch
    else:
        assert not env.config_path.parent.exists()
    assert capsys.readouterr().out == ""


def test_supervised_adoption_uses_private_objects_without_common_root_acl(monkeypatch, tmp_path):
    from ai_commerce.remote import _private_state, local_completion_handoff as handoff

    env, repo, home, _, events = logon_fixture(monkeypatch, tmp_path)
    root = home / "AI-Commerce"
    calls = []
    descriptors = []
    open_file = _private_state._Transaction.open

    def track_open(transaction, name, flags):
        assert transaction.state.path == env.config_path and flags == os.O_RDONLY
        fd = open_file(transaction, name, flags)
        descriptors.append(fd)
        return fd

    def identity(path):
        calls.append(path)
        if path in (root, home, Path(home.anchor)):
            handoff._check_windows_acl("S-1-5-21-4-5-6-1001",
                                       [("allow", "S-1-5-32-545")], _OPERATOR_SID)
        if path == env.config_path and descriptors:
            # The post-read custody check must still hold the file open.
            assert os.fstat(descriptors[0]).st_size == path.stat().st_size
        return _OPERATOR_SID

    monkeypatch.setattr(handoff, "_private_identity", identity)
    monkeypatch.setattr(_private_state._Transaction, "open", track_open)
    before = env.config_path.read_bytes()
    assert ca._read_supervised_9444_config(env.config_path, home, repo, _OPERATOR_SID) == (
        env, json.loads(before))
    assert calls == [env.config_path.parent, env.config_path] * 2 and len(descriptors) == 1
    with pytest.raises(handoff.HandoffBlocked, match="^HANDOFF_PERMISSIONS_INVALID$"):
        ca._read_9444_config(env.config_path, home, repo, _OPERATOR_SID)
    assert env.config_path.read_bytes() == before and events == []


@pytest.mark.parametrize("private_parent", [True, False])
def test_supervised_adoption_of_root_level_config_requires_private_parent(
        monkeypatch, tmp_path, private_parent):
    from ai_commerce.remote import local_completion_handoff as handoff

    env, repo, home, _, _ = logon_fixture(monkeypatch, tmp_path)
    root = home / "AI-Commerce"
    config = root / "chrome.json"
    env.config_path.rename(config)

    def identity(path):
        if path == root and not private_parent:
            raise handoff.HandoffBlocked("HANDOFF_PERMISSIONS_INVALID")
        return _OPERATOR_SID

    monkeypatch.setattr(handoff, "_private_identity", identity)
    if private_parent:
        current, _ = ca._read_supervised_9444_config(config, home, repo, _OPERATOR_SID)
        assert current == ca.replace(env, config_path=config)
    else:
        with pytest.raises(handoff.HandoffBlocked, match="^HANDOFF_PERMISSIONS_INVALID$"):
            ca._read_supervised_9444_config(config, home, repo, _OPERATOR_SID)


@pytest.mark.skipif(os.name != "nt", reason="requires Windows directory handles")
def test_supervised_adoption_fails_closed_when_ancestor_handle_cannot_be_pinned(monkeypatch, tmp_path):
    from ai_commerce.remote import _private_state

    env, repo, home, _, events = logon_fixture(monkeypatch, tmp_path)
    open_handle = _private_state._windows_handle

    def pin(path, flags, **kwargs):
        if path == home / "AI-Commerce":
            assert kwargs["directory"] and flags == 0
            raise _private_state.PrivateStateError("PATH_UNSAFE")
        return open_handle(path, flags, **kwargs)

    monkeypatch.setattr(_private_state, "_windows_handle", pin)
    with pytest.raises(ca._EnrollmentHold, match="^CHROME_CONFIG_ANCESTOR_PIN_UNPROVEN$"):
        ca._read_supervised_9444_config(env.config_path, home, repo, _OPERATOR_SID)
    assert events == []


@pytest.mark.parametrize("fault, code", [
    ("port", "CONFIG_UNTRUSTED"), ("schema", "CONFIG_INVALID"),
    ("duplicate", "CONFIG_DUPLICATE_KEY"), ("oversize", "CONFIG_INVALID"),
])
def test_supervised_adoption_rejects_invalid_config(monkeypatch, tmp_path, fault, code):
    env, repo, home, _, events = logon_fixture(monkeypatch, tmp_path)
    raw = env.config_path.read_bytes()
    if fault == "port":
        raw = raw.replace(b":9444", b":9222")
    elif fault == "schema":
        raw = raw.replace(b'"version": 1', b'"version": true')
    elif fault == "duplicate":
        raw = b'{"version": 1, ' + raw[1:]
    else:
        raw += b" " * 8192
    env.config_path.write_bytes(raw)
    with pytest.raises((ca._EnrollmentHold, ca.AcquisitionBlocked), match=f"^{code}$"):
        ca._read_supervised_9444_config(env.config_path, home, repo, _OPERATOR_SID)
    assert env.config_path.read_bytes() == raw and events == []


def test_9444_creation_still_requires_private_root(monkeypatch, tmp_path):
    from ai_commerce.remote import local_completion_handoff as handoff

    env, repo, home, _, events = enrollment_fixture(monkeypatch, tmp_path)

    def identity(path):
        if path == home / "AI-Commerce":
            raise handoff.HandoffBlocked("HANDOFF_PERMISSIONS_INVALID")
        return _OPERATOR_SID

    monkeypatch.setattr(handoff, "_private_identity", identity)
    assert_enrollment_hold(ca.enroll_existing_9444(repo, opt_in=True), "OPERATOR_OWNERSHIP_UNPROVEN")
    assert not env.config_path.parent.exists()
    assert [tx.operations for tx in ca._NativeEnrollment.instances] == [["pin", "close"]]
    assert "signature" not in events


@pytest.mark.parametrize("gate", ["non_windows", "noninteractive_runner", "session_zero",
    "missing_token", "elevated", "github_actions", "github_event", "github_run"])
def test_n3a_logon_requires_current_interactive_owner(monkeypatch, tmp_path, gate):
    _, repo, _, _, events = logon_fixture(monkeypatch, tmp_path)
    if gate == "non_windows":
        ca.os.name = "posix"
    elif gate == "noninteractive_runner":
        ca.sys.stdin.isatty = lambda: False
    elif gate == "session_zero":
        monkeypatch.setattr(ca, "_interactive_session", lambda: 0)
    elif gate in {"missing_token", "elevated"}:
        def unavailable():
            raise ca.AcquisitionBlocked("WINDOWS_TOKEN_UNAVAILABLE" if gate == "missing_token"
                                        else "ELEVATED_CHROME_DISALLOWED")
        monkeypatch.setattr(ca, "_interactive_session", unavailable)
    else:
        ca.os.environ[{"github_actions": "GITHUB_ACTIONS", "github_event": "GITHUB_EVENT_PATH",
                       "github_run": "GITHUB_RUN_ID"}[gate]] = "private-runner-value"
    assert_logon_hold(ca.assess_logon_9444(repo), "WAIT_INTERACTIVE_OWNER")
    assert events == []


@pytest.mark.parametrize("case", ["partial", "duplicate_config", "legacy_only", "directory",
    "duplicate_key", "invalid_json", "wrong_port", "unsafe_acl", "foreign_config_sid",
    "config_reparse", "profile_reparse", "executable_reparse"])
def test_n3a_logon_refuses_unsafe_or_incomplete_config(monkeypatch, tmp_path, case):
    from ai_commerce.remote import local_completion_handoff
    env, repo, home, _, events = logon_fixture(monkeypatch, tmp_path)
    config = env.config_path
    if case in {"partial", "legacy_only", "directory"}:
        config.unlink()
        if case == "legacy_only":
            config.parent.rmdir()
        elif case == "directory":
            config.mkdir()
    if case in {"legacy_only", "duplicate_config"}:
        (home / "AI-Commerce" / "chrome.json").write_text("{}")
    elif case == "duplicate_key":
        config.write_text(config.read_text()[:-1] + ', "allow_launch": true}')
    elif case == "invalid_json":
        config.write_text("private invalid bytes")
    elif case == "wrong_port":
        config.write_text(config.read_text().replace(":9444", ":9333"))
    elif case == "unsafe_acl":
        def unsafe(path):
            raise local_completion_handoff.HandoffBlocked("private path/SID/token")
        monkeypatch.setattr(local_completion_handoff, "_private_identity", unsafe)
    elif case == "foreign_config_sid":
        monkeypatch.setattr(local_completion_handoff, "_private_identity",
            lambda path: "S-1-5-21-1-2-3-1002" if path == config else _OPERATOR_SID)
    elif case.endswith("_reparse"):
        unsafe_path = {"config_reparse": config,
                       "profile_reparse": env.user_data_dir / env.profile_directory,
                       "executable_reparse": env.executable}[case]
        original = ca._no_links
        monkeypatch.setattr(ca, "_no_links", lambda path: path != unsafe_path and original(path))
    assert_logon_hold(ca.assess_logon_9444(repo), "CONFIG_UNTRUSTED")
    assert events == []


@pytest.mark.parametrize("case", ["wrong_port", "foreign_pid", "duplicate_pid", "foreign_sid",
    "wrong_session", "foreign_executable", "foreign_argv", "foreign_profile", "foreign_address",
    "duplicate_listener", "unsigned", "missing_creation", "extra_switch"])
def test_n3a_logon_never_reuses_foreign_or_ambiguous_listener(monkeypatch, tmp_path, case):
    env, repo, _, snapshot, _ = logon_fixture(monkeypatch, tmp_path, running=True)
    proc, row = snapshot["processes"][0], snapshot["listeners"][0]
    command = env.command()
    if case == "wrong_port":
        row["LocalPort"] = 9333
    elif case == "foreign_pid":
        row["OwningProcess"] = 999
    elif case == "duplicate_pid":
        snapshot["processes"].append(dict(proc))
    elif case == "foreign_sid":
        proc["OwnerSid"] = "S-1-5-21-1-2-3-1002"
    elif case == "wrong_session":
        proc["SessionId"] = 2
    elif case == "foreign_executable":
        proc["ExecutablePath"] = str(tmp_path / "foreign.exe")
    elif case == "foreign_argv":
        command[0] = str(tmp_path / "foreign.exe")
    elif case == "foreign_profile":
        command = [a.replace("--profile-directory=Default", "--profile-directory=Other") for a in command]
    elif case == "foreign_address":
        row["LocalAddress"] = "0.0.0.0"
    elif case == "duplicate_listener":
        snapshot["listeners"].append(dict(row))
    elif case == "missing_creation":
        proc["CreationDate"] = None
    elif case == "extra_switch":
        command.append("--unregistered-switch")
    else:
        def unsigned(env):
            raise ca.AcquisitionBlocked("CHROME_EXECUTABLE_UNTRUSTED")
        monkeypatch.setattr(ca, "_verify_google_chrome", unsigned)
    proc["CommandLine"] = json.dumps(command)
    assert_logon_hold(ca.assess_logon_9444(repo), "UNTRUSTED_OWNER")


@pytest.mark.parametrize("marker", ca._MARKERS)
@pytest.mark.parametrize("symlink", [False, True])
def test_n3a_logon_holds_profile_markers_without_removing_them(monkeypatch, tmp_path, marker, symlink):
    env, repo, _, _, _ = logon_fixture(monkeypatch, tmp_path)
    path = env.user_data_dir / marker
    if symlink:
        # Synthetic dangling link lstat evidence; no Windows link privilege needed.
        original = Path.lstat
        def lstat(current, *args, **kwargs):
            if current == path:
                return env.user_data_dir.stat()
            return original(current, *args, **kwargs)
        monkeypatch.setattr(Path, "lstat", lstat)
    else:
        path.write_bytes(b"private marker; do not interpret or delete")
    assert_logon_hold(ca.assess_logon_9444(repo), "PROFILE_LOCK_HOLD")
    if not symlink:
        assert path.read_bytes() == b"private marker; do not interpret or delete"


def test_n3a_9333_only_is_not_a_9444_enrollment(monkeypatch, tmp_path):
    env, repo, _, snapshot, _ = logon_fixture(monkeypatch, tmp_path, enrolled=False, running=True)
    snapshot["listeners"] = []  # The 9444 query has no listener; leave 9333 alone.
    snapshot["processes"][0]["CommandLine"] = json.dumps([
        a.replace("--remote-debugging-port=9444", "--remote-debugging-port=9333") for a in env.command()])
    assert_logon_hold(ca.assess_logon_9444(repo), "FIRST_SUPERVISED_ENROLLMENT_REQUIRED")
    assert not env.config_path.parent.exists()


def test_n3a_exact_9444_off_without_config_never_invents_private_inputs(monkeypatch, tmp_path):
    _, repo, home, _, _ = logon_fixture(monkeypatch, tmp_path, enrolled=False)
    def forbidden(*args, **kwargs):
        pytest.fail("OFF without enrollment must not invent executable/profile candidates")
    for name in ("_environment_from_value", "_existing_9444_candidate", "_enrollment_location"):
        monkeypatch.setattr(ca, name, forbidden)
    before = set(home.rglob("*"))
    assert_logon_hold(ca.assess_logon_9444(repo), "FIRST_SUPERVISED_ENROLLMENT_REQUIRED")
    assert set(home.rglob("*")) == before


@pytest.mark.parametrize("case", ["timeout", "exception", "partial", "unparseable",
                                   "concurrent_9444", "active_profile"])
def test_n3a_absence_requires_independent_complete_evidence(monkeypatch, tmp_path, case):
    env, repo, _, snapshot, events = logon_fixture(monkeypatch, tmp_path)
    expected = "ABSENCE_UNPROVEN"
    if case in {"timeout", "exception"}:
        def unavailable(port):
            events.append("failed inventory")
            raise TimeoutError("private arguments/WS/token") if case == "timeout" else RuntimeError("private")
        monkeypatch.setattr(ca, "_query_windows", unavailable)
    elif case == "partial":
        snapshot.pop("processes")
    else:
        command = env.command()
        if case == "active_profile":
            command = [a.replace("--remote-debugging-port=9444", "--remote-debugging-port=9333") for a in command]
            expected = "PROFILE_LOCK_HOLD"
        else:
            expected = "UNTRUSTED_OWNER"
        snapshot["processes"] = [{**owner(env), "CommandLine": None if case == "unparseable"
                                  else json.dumps(command)}]
    assert_logon_hold(ca.assess_logon_9444(repo), expected)
    assert len(events) <= 2  # One inventory and, where applicable, one signature; no retry.


@pytest.mark.parametrize("change", ["session", "sid", "config", "concurrent_start", "pid_reuse", "timeout"])
def test_n3a_logon_drift_is_unknown_with_no_second_start(monkeypatch, tmp_path, change):
    import copy
    from ai_commerce.remote import local_wake_entry
    env, repo, _, snapshot, _ = logon_fixture(monkeypatch, tmp_path, running=change == "pid_reuse")
    original = ca._logon_observation
    observations = []
    def observe(checkout):
        observations.append("read")
        if len(observations) == 2:
            if change == "session":
                monkeypatch.setattr(ca, "_interactive_session", lambda: 2)
            elif change == "sid":
                monkeypatch.setattr(local_wake_entry, "_windows_process_sid", lambda: "S-1-5-21-1-2-3-1002")
            elif change == "config":
                env.config_path.write_text(env.config_path.read_text().replace('"allow_launch": false', '"allow_launch": true'))
            elif change == "timeout":
                raise TimeoutError("private WS/token/arguments")
            elif change == "pid_reuse":
                snapshot["processes"][0]["CreationDate"] = "2026-11-14T02:00:00Z"
            else:
                snapshot.update(listeners=[{"LocalAddress": "127.0.0.1", "LocalPort": 9444, "OwningProcess": 123}],
                    processes=[{**owner(env), "OwnerSid": _OPERATOR_SID,
                        "CreationDate": "2026-11-14T01:00:00Z", "CommandLine": json.dumps(env.command())}])
        return original(checkout)
    monkeypatch.setattr(ca, "_logon_observation", observe)
    before = copy.deepcopy(snapshot)
    assert_logon_hold(ca.assess_logon_9444(repo), "UNKNOWN_EFFECT")
    assert observations == ["read", "read"]
    if change in {"session", "sid", "config", "timeout"}:
        assert snapshot == before


@pytest.mark.parametrize("grant", [None, False, True, {},
    {"operation": "deliver_wake", "human_consent": True},
    {"operation": "start_chrome", "signature": "synthetic", "valid_until": 9999999999999},
    {"operation": "start_chrome", "revoked": True},
    {"operation": "start_chrome", "valid_until": 0},
    {"status": "START_ONCE_READY", "allow_launch": True},
    {"status": "UNKNOWN_EFFECT"},
])
def test_n3a_private_effect_seam_never_accepts_unverified_grants(monkeypatch, tmp_path, grant):
    def forbidden(*args, **kwargs):
        pytest.fail("Undeployed effect seam must return before all reads and effects")
    for name in ("assess_logon_9444", "_enrollment_operator", "_query_windows", "run",
                 "_probe_cdp", "verify_playwright_attach"):
        monkeypatch.setattr(ca, name, forbidden)
    monkeypatch.setattr(ca.subprocess, "Popen", forbidden)
    monkeypatch.setattr(ca.subprocess, "run", forbidden)
    class UntrustedGrant:
        def __getattribute__(self, name):
            pytest.fail("Grant callbacks/attributes are not a native authority")
    for supplied in (grant, UntrustedGrant()):
        for request_id in ("same-logon", "same-logon", "new-logon"):
            assert_logon_hold(ca._start_or_reuse_9444(tmp_path, request_id=request_id,
                                                   grant=supplied), "BLOCKED_NOT_DEPLOYED")


def test_n3a_public_diagnostics_sanitize_private_values(monkeypatch, tmp_path, capsys):
    env, repo, home, _, _ = logon_fixture(monkeypatch, tmp_path)
    def unknown(port):
        raise RuntimeError(f"{home} {_OPERATOR_SID} PID=123 --private ws://private token=secret")
    monkeypatch.setattr(ca, "_query_windows", unknown)
    results = [ca.assess_logon_9444(repo),
               ca._start_or_reuse_9444(repo, request_id="private request", grant={"token": "secret"})]
    for result in results:
        public = json.dumps(result)
        assert all(value not in public for value in (str(home), str(env.executable), _OPERATOR_SID,
                   "PID=", "--private", "ws://", "secret", "private request"))
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("command", ["assess-logon-9444", "start-or-reuse-9444"])
def test_n3a_policy_and_private_adapter_are_not_cli_operations(monkeypatch, tmp_path, command, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("Public CLI must not dispatch logon policy/effects")
    monkeypatch.setattr(ca, "assess_logon_9444", forbidden)
    monkeypatch.setattr(ca, "_start_or_reuse_9444", forbidden)
    with pytest.raises(SystemExit) as exc:
        ca.main([command, "--checkout", str(tmp_path), "--opt-in"])
    assert exc.value.code == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("enrolled,allow_launch,running,code", [
    (False, False, False, "FIRST_SUPERVISED_ENROLLMENT_REQUIRED"),
    (True, False, False, "LAUNCH_GRANT_REQUIRED"),
    (True, True, False, "BLOCKED_NOT_DEPLOYED"),
    (True, False, True, "REUSE_ONLY"),
])
def test_n3b_private_assessment_retains_exact_n3a_inputs_without_authority(
        monkeypatch, tmp_path, enrolled, allow_launch, running, code):
    env, repo, home, snapshot, events = logon_fixture(monkeypatch, tmp_path,
        enrolled=enrolled, allow_launch=allow_launch, running=running)
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    result = ca._assess_logon_9444_private(repo)
    assert type(result) is ca._Logon9444Assessment
    assert result.code == code
    (local, session, sid), current, identity = result.observation
    assert (local, session, sid) == (home, 1, _OPERATOR_SID)
    assert current == (env if enrolled else None)
    assert identity == ca._logon_inventory(snapshot)[1]
    assert events.count("inventory") == 2
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before
    assert not ca._NativeEnrollment.instances
    assert_logon_hold(ca._logon_result(result.code), code)
    for secret in (str(env.config_path), str(env.executable), _OPERATOR_SID, "CreationDate"):
        assert secret not in repr(result)
        assert secret not in json.dumps(ca._logon_result(result.code))


def test_n3b_changed_private_assessment_discards_all_target_inputs(monkeypatch, tmp_path):
    env, repo, _, _, events = logon_fixture(monkeypatch, tmp_path, allow_launch=True)
    original = ca._logon_observation
    calls = []
    def observe(checkout):
        calls.append("read")
        if len(calls) == 2:
            env.config_path.write_text(env.config_path.read_text().replace('"allow_launch": true',
                                                                          '"allow_launch": false'))
        return original(checkout)
    monkeypatch.setattr(ca, "_logon_observation", observe)
    result = ca._assess_logon_9444_private(repo)
    assert result.code == "UNKNOWN_EFFECT"
    assert result.observation is None
    assert calls == ["read", "read"]
    assert events.count("inventory") == 2
    assert not ca._NativeEnrollment.instances


@pytest.mark.parametrize("command", ["preflight-9444", "preflight_9444", "native-9444"])
def test_n3b_contract_is_not_a_public_cli_mode(tmp_path, command, capsys):
    with pytest.raises(SystemExit) as exc:
        ca.main([command, "--checkout", str(tmp_path), "--opt-in"])
    assert exc.value.code == 2
    assert capsys.readouterr().out == ""


# WH01B L1A: offline lifecycle evidence only. These tests neither execute a
# Windows inventory nor establish native custody, launch or deployment proof.
_PRIOR_9444_CONFIGS = (
    "Chrome-Acquisition/config.json", "D5-Isolated-9444-Trial/config.json",
    "WakeHub/config.json", "WakeHub-9444/config.json", "chrome.json", "chrome-acquisition.json",
)


@pytest.mark.parametrize("case,code", [
    ("wrong_port", "WINDOWS_PROBE_INVALID"),
    ("duplicate_listener", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("unknown_owner", "PROCESS_IDENTITY_UNKNOWN"),
    ("foreign_pid", "FOREIGN_PORT_OWNER"),
])
def test_l1a_inventory_diagnostics_stay_out_of_legacy_cli(monkeypatch, tmp_path, case, code):
    env, _, _, snapshot, _ = logon_fixture(monkeypatch, tmp_path, running=True)
    if case == "wrong_port":
        snapshot["listeners"][0]["LocalPort"] = 9333
    elif case == "duplicate_listener":
        snapshot["listeners"].append(dict(snapshot["listeners"][0]))
    elif case == "unknown_owner":
        snapshot["processes"][0]["OwnerSid"] = None
    else:
        snapshot["listeners"][0]["OwningProcess"] = 999
    with pytest.raises(ca._Lifecycle9444Hold, match=f"^{code}$") as exc:
        ca._lifecycle_inventory(env, snapshot, session=1, sid=_OPERATOR_SID)
    assert not isinstance(exc.value, ca.AcquisitionBlocked)


@pytest.mark.parametrize("relative", _PRIOR_9444_CONFIGS)
def test_l1a_each_finite_config_is_recognized_without_adoption(monkeypatch, tmp_path, relative):
    env, repo, home, _, _ = logon_fixture(monkeypatch, tmp_path, allow_launch=True)
    target = home / "AI-Commerce" / relative
    if target != env.config_path:
        target.parent.mkdir(exist_ok=True)
        env.config_path.rename(target)
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    registry = ca._config_9444_registry(home, repo)
    assert registry.selected == target and registry.present == (target,)
    result = ca._assess_lifecycle_9444(repo)
    assert result.state == ("OFF_CLEAN_ENROLLED" if target == registry.canonical else "LEGACY_CANDIDATE")
    assert result.status == "HOLD" and result.native_adapter == "BLOCKED_NOT_DEPLOYED"
    if target != registry.canonical:
        assert result.dependency == "ATTENDED_LEGACY_RECONCILIATION_REQUIRED"
        assert_logon_hold(ca.assess_logon_9444(repo), "CONFIG_UNTRUSTED")
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before
    assert json.loads(target.read_text())["allow_launch"] is True
    assert not ca._NativeEnrollment.instances


@pytest.mark.parametrize("relative", _PRIOR_9444_CONFIGS[1:])
def test_l1a_canonical_precedence_never_accepts_duplicate_config(monkeypatch, tmp_path, relative):
    env, repo, home, _, events = logon_fixture(monkeypatch, tmp_path)
    duplicate = home / "AI-Commerce" / relative
    duplicate.parent.mkdir(exist_ok=True)
    duplicate.write_bytes(env.config_path.read_bytes())  # Identical bytes are still ambiguous.
    registry = ca._config_9444_registry(home, repo)
    assert registry.selected == env.config_path and len(registry.present) == 2
    result = ca._assess_lifecycle_9444(repo)
    assert (result.state, result.code) == ("CONFIG_NOT_ENROLLED", "CONFIG_AMBIGUOUS")
    assert result.observation is None
    assert_logon_hold(ca.assess_logon_9444(repo), "CONFIG_UNTRUSTED")
    assert_enrollment_hold(ca.assess_existing_9444(repo), "ENROLLMENT_CONFIG_EXISTS")
    assert events == []


def test_l1a_registry_is_finite_and_legacy_duplicates_hold(monkeypatch, tmp_path):
    _, repo, home, _, events = logon_fixture(monkeypatch, tmp_path, enrolled=False)
    root = home / "AI-Commerce"
    unrelated = root / "arbitrary" / "deep" / "config.json"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("unregistered content")
    assert ca._config_9444_registry(home, repo).present == ()
    assert ca._assess_lifecycle_9444(repo).state == "CONFIG_NOT_ENROLLED"
    for relative in ("WakeHub/config.json", "D5-Isolated-9444-Trial/config.json"):
        path = root / relative
        path.parent.mkdir()
        path.write_text("untrusted prior config")
    assert ca._assess_lifecycle_9444(repo).code == "CONFIG_AMBIGUOUS"
    assert events == []


@pytest.mark.parametrize(("fault", "code", "check"), [
    (None, None, None),
    ("duplicate", "LOCAL_CONFIG_AMBIGUOUS", "LEGACY_REGISTRY_AMBIGUOUS"),
    ("registry_path", "ENROLLMENT_PATH_UNSAFE", "LEGACY_REGISTRY_DISCOVERY"),
    ("wrong_port", "CONFIG_UNTRUSTED", "CONFIG_SCHEMA"),
    ("invalid", "CONFIG_INVALID", "CONFIG_SCHEMA"),
    ("invalid_path", "CHROME_PATH_INVALID", "CONFIG_PATH"),
    ("malformed_json", "CONFIG_INVALID", "CONFIG_JSON"),
    ("duplicate_json_key", "CONFIG_DUPLICATE_KEY", "CONFIG_JSON"),
    ("oversize", "CONFIG_INVALID", "CONFIG_FILE_READ"),
    ("file_read", "CONFIG_INVALID", "CONFIG_FILE_READ"),
    ("foreign_owner", "CONFIG_UNTRUSTED", "CONFIG_FILE_CUSTODY"),
    ("foreign_profile_owner", "OPERATOR_OWNERSHIP_UNPROVEN", "PROFILE_CUSTODY"),
    ("root_acl", None, None),
    ("parent_acl", None, None),
    ("file_acl", "HANDOFF_PERMISSIONS_INVALID", "CONFIG_FILE_CUSTODY"),
    ("profile_acl", "OPERATOR_OWNERSHIP_UNPROVEN", "PROFILE_CUSTODY"),
])
def test_supervisor_adopts_only_a_valid_sole_d5_config(monkeypatch, tmp_path, fault, code, check):
    from ai_commerce.remote import _private_state, local_completion_handoff as handoff

    env, repo, home, _, events = logon_fixture(monkeypatch, tmp_path, allow_launch=True)
    d5 = home / "AI-Commerce" / "D5-Isolated-9444-Trial" / "config.json"
    d5.parent.mkdir()
    if fault == "duplicate":
        d5.write_bytes(env.config_path.read_bytes())
    else:
        env.config_path.rename(d5)
    if fault == "wrong_port":
        value = json.loads(d5.read_bytes())
        value["cdp_endpoint"] = "http://127.0.0.1:9333"
        d5.write_text(json.dumps(value), encoding="utf-8")
    elif fault == "invalid":
        d5.write_text("{}", encoding="utf-8")
    elif fault == "invalid_path":
        value = json.loads(d5.read_bytes())
        value["executable"] = "private-invalid.exe"
        d5.write_text(json.dumps(value), encoding="utf-8")
    elif fault == "malformed_json":
        d5.write_text('{"private":', encoding="utf-8")
    elif fault == "duplicate_json_key":
        d5.write_text('{"version":1,"version":1}', encoding="utf-8")
    elif fault == "oversize":
        d5.write_bytes(b" " * 8193)
    elif fault == "file_read":
        real_open = _private_state._Transaction.open

        def unreadable(transaction, name, flags):
            if transaction.state.path == d5:
                raise OSError("private read error")
            return real_open(transaction, name, flags)

        monkeypatch.setattr(_private_state._Transaction, "open", unreadable)
    elif fault == "registry_path":
        no_links = ca._no_links
        monkeypatch.setattr(ca, "_no_links", lambda path: path != env.config_path and no_links(path))

    failed_custody = {"root_acl": home / "AI-Commerce", "parent_acl": d5.parent, "file_acl": d5,
                      "profile_acl": env.user_data_dir}

    def identity(path):
        if path == failed_custody.get(fault):
            raise handoff.HandoffBlocked("HANDOFF_PERMISSIONS_INVALID")
        if fault == "foreign_profile_owner" and path == env.user_data_dir:
            return "S-1-5-21-11-22-33-1002"
        return _OPERATOR_SID

    monkeypatch.setattr(handoff, "_private_identity", identity)
    sid = "S-1-5-21-11-22-33-1002" if fault == "foreign_owner" else _OPERATOR_SID
    before = d5.read_bytes()
    checks = []
    observer = ca._supervisor_config_failure
    adopted = None
    token = observer.set(checks.append)
    try:
        if code is None:
            adopted = ca._supervisor_9444_environment(home, repo, sid)
            assert adopted == ca.replace(env, config_path=d5)
        else:
            with pytest.raises((ca._EnrollmentHold, ca.AcquisitionBlocked, handoff.HandoffBlocked), match=f"^{code}$"):
                ca._supervisor_9444_environment(home, repo, sid)
    finally:
        observer.reset(token)
    assert [item.name for item in checks] == ([] if check is None else [check])

    # Scope strict negative assertions separately so their observer checks stay
    # isolated from the health-only adoption assertion above.
    if fault in ("root_acl", "parent_acl"):
        strict_read_checks = []
        strict_token = observer.set(strict_read_checks.append)
        try:
            with pytest.raises(handoff.HandoffBlocked, match="^HANDOFF_PERMISSIONS_INVALID$"):
                ca._read_9444_config(d5, home, repo, sid)
        finally:
            observer.reset(strict_token)
        expected_read_check = "CONFIG_ROOT_CUSTODY" if fault == "root_acl" else "CONFIG_PARENT_CUSTODY"
        assert [item.name for item in strict_read_checks] == [expected_read_check]

        strict_custody_checks = []
        custody_token = observer.set(strict_custody_checks.append)
        try:
            with pytest.raises((ca._EnrollmentHold, ca.AcquisitionBlocked), match="^OPERATOR_OWNERSHIP_UNPROVEN$"):
                ca._check_enrollment_custody(adopted, home, sid)
        finally:
            observer.reset(custody_token)
        assert [item.name for item in strict_custody_checks] == (
            ["CONFIG_FILE_CUSTODY"] if fault == "root_acl" else []
        )
    assert d5.read_bytes() == before and events == []


@pytest.mark.parametrize(("fault", "code"), [
    (None, None),
    ("chrome_parent_acl", None),
    ("chrome_root_and_parent_acl", None),
    ("missing", "LOCAL_CONFIG_REQUIRED"),
    ("duplicate", "LOCAL_CONFIG_AMBIGUOUS"),
    ("invalid", "LOCAL_CONFIG_INVALID"),
    ("invalid_runtime", "LOCAL_CONFIG_INVALID"),
    ("chrome_file_acl", "LOCAL_CONFIG_INVALID"),
    ("profile_acl", "LOCAL_CONFIG_INVALID"),
    ("unsigned", "LOCAL_CONFIG_INVALID"),
    ("stale_user_config", "LOCAL_CONFIG_STALE"),
])
def test_protected_supervisor_resolves_sole_d5_without_wakehub_acl_or_writes(monkeypatch, tmp_path, fault, code):
    from ai_commerce.remote import local_completion_handoff as handoff
    from ai_commerce.wakehub_runtime import runner

    legacy_run = ca.run
    env, repo, home, _, events = logon_fixture(monkeypatch, tmp_path, allow_launch=True)
    private = home / "AI-Commerce"
    d5 = private / "D5-Isolated-9444-Trial" / "config.json"
    d5.parent.mkdir()
    wakehub = private / "WakeHub"
    wakehub.mkdir()
    if fault != "missing":
        d5.write_bytes(b"{}" if fault == "invalid" else env.config_path.read_bytes())
    if fault != "duplicate":
        env.config_path.unlink()
    if fault == "invalid_runtime":
        (wakehub / "runtime-config.json").write_text("{}", encoding="utf-8")

    def identity(path):
        aces = (("allow", _OPERATOR_SID), ("allow", "S-1-5-18"))
        if (path == wakehub
                or (path == d5.parent and fault in ("chrome_parent_acl", "chrome_root_and_parent_acl"))
                or (path == private and fault == "chrome_root_and_parent_acl")
                or (path == d5 and fault == "chrome_file_acl")
                or (path == env.user_data_dir and fault == "profile_acl")):
            aces += (("allow", "S-1-5-32-545"),)  # BUILTIN\Users
        handoff._check_windows_acl(_OPERATOR_SID, aces, _OPERATOR_SID)
        return _OPERATOR_SID

    if fault == "unsigned":
        def unsigned(_):
            raise ca.AcquisitionBlocked("CHROME_EXECUTABLE_UNTRUSTED")
        monkeypatch.setattr(ca, "_verify_google_chrome", unsigned)
    monkeypatch.setattr(handoff, "_private_identity", identity)
    monkeypatch.setattr(runner, "_private_identity", identity)
    monkeypatch.delenv(runner._RUNTIME_CONFIG_ENV, raising=False)
    monkeypatch.setattr(runner, "_user_runtime_config",
                        lambda _: str(wakehub / "missing.json") if fault == "stale_user_config" else None)
    owner = home, 1, _OPERATOR_SID

    def resolve():
        return runner._resolve_runtime_config(repo, owner=owner, observe_only=True, protected=True)

    before = {path: path.read_bytes() if path.is_file() else None for path in private.rglob("*")}
    if code is None:
        legacy = ca.load_environment(d5, repo, local_app_data=home)
        assert legacy_run(legacy, launch=False, opt_in=False)["status"] == "NOT_RUNNING"
        with pytest.raises(handoff.HandoffBlocked, match="^HANDOFF_PERMISSIONS_INVALID$"):
            identity(wakehub)
        path, pin = resolve()
        assert path == d5 and resolve() == (path, pin)
        chrome, child_pin = runner._observe_only_config(d5, repo, owner, lambda: False, protected=True)
        assert isinstance(chrome, runner.NativeChrome9444)
        assert chrome.legacy_health_only is True and chrome.adapter is None
        assert chrome.environment == legacy and child_pin == pin
        assert events == ["signature", "inventory", "signature", "signature"]
    else:
        with pytest.raises(runner.RuntimeHold, match=f"^{code}$"):
            resolve()
        assert events == []
    assert {path: path.read_bytes() if path.is_file() else None for path in private.rglob("*")} == before


@pytest.mark.parametrize("running", [False, True])
def test_protected_legacy_health_tick_allows_root_and_parent_acl_only_for_health_only(
        monkeypatch, tmp_path, running):
    from contextlib import nullcontext
    from ai_commerce.remote import local_completion_handoff as handoff
    from ai_commerce.remote.conversation_binding import ResolvedBinding
    from ai_commerce.wakehub_runtime import runner

    env, repo, home, snapshot, events = logon_fixture(monkeypatch, tmp_path, allow_launch=True, running=running)
    private = home / "AI-Commerce"
    d5 = private / "D5-Isolated-9444-Trial" / "config.json"
    d5.parent.mkdir()
    nested_parent = private / "D5-Profile-Parent"
    nested_profile = nested_parent / "UserData"
    (nested_profile / env.profile_directory).mkdir(parents=True)
    raw_value = json.loads(env.config_path.read_bytes())
    raw_value["user_data_dir"] = str(nested_profile)
    d5.write_text(json.dumps(raw_value), encoding="utf-8")
    env.config_path.unlink()
    d5_env = ca.load_environment(d5, repo, local_app_data=home)
    if running:
        snapshot["processes"][0]["CommandLine"] = json.dumps(d5_env.command())

    broad_dirs = {private, d5.parent, nested_parent}

    def identity(path):
        aces = (("allow", _OPERATOR_SID), ("allow", "S-1-5-18"))
        if path in broad_dirs:
            aces += (("allow", "S-1-5-32-545"),)  # BUILTIN\Users on root/parent only
        handoff._check_windows_acl(_OPERATOR_SID, aces, _OPERATOR_SID)
        return _OPERATOR_SID

    cdp_probes = []
    monkeypatch.setattr(handoff, "_private_identity", identity)
    monkeypatch.setattr(runner, "_private_identity", identity)
    monkeypatch.setattr(ca, "_probe_cdp", lambda current: cdp_probes.append(current))
    monkeypatch.setattr(ca, "_clean_launch_pending", lambda: False)
    monkeypatch.setattr(ca, "_enrollment_operator", lambda *, attended=True, protocol_only=False: (home, 1, _OPERATOR_SID))
    monkeypatch.setattr(runner, "_supervised_desktop", lambda session, sid: f"desktop:{session}:{sid}")
    monkeypatch.setattr(runner, "_supervisor_slot", lambda *a, **k: nullcontext())
    monkeypatch.setattr(runner, "_user_runtime_config", lambda _: None)
    monkeypatch.delenv(runner._RUNTIME_CONFIG_ENV, raising=False)
    owner = home, 1, _OPERATOR_SID

    # Probe and resolver both succeed for protected legacy health-only.
    probed, probe_code = runner._probe_supervisor_config(repo, owner)
    assert probe_code == "LEGACY_9444_VERIFIED"
    path, pin = runner._resolve_runtime_config(repo, owner=owner, observe_only=True, protected=True)
    assert (path, pin) == probed and path == d5

    published = []
    monkeypatch.setattr(runner, "_deployment_health", lambda _, *, health_only: (published.append, lambda: None))
    deployment = {"config_digest": pin, "session": 1, "sid": _OPERATOR_SID,
                  "desktop": f"desktop:1:{_OPERATOR_SID}"}
    before = {item: item.read_bytes() if item.is_file() else None for item in private.rglob("*")}
    result = runner.run_supervisor(path, repo, max_ticks=1, observe_only=True, _deployment=deployment)
    expected_health = "CHROME_OWNED" if running else "CHROME_ABSENT"
    assert result.code == expected_health and result.chrome_health == expected_health
    assert published == [expected_health]
    assert len(cdp_probes) == (2 if running else 0)
    assert {item: item.read_bytes() if item.is_file() else None for item in private.rglob("*")} == before

    # Legacy health-only NativeChrome9444 refuses attach, chat, preflight and send.
    chrome, _ = runner._observe_only_config(d5, repo, owner, lambda: False, protected=True)
    assert isinstance(chrome, runner.NativeChrome9444) and chrome.legacy_health_only is True
    binding = ResolvedBinding("chat-a", 1, "https://chatgpt.com/c/00000000-0000-0000-0000-000000000001",
                              "http://127.0.0.1:9444")
    reg = runner.Registration(binding, "a" * 40, "GITHUB_AUTHENTICATED")
    evt = runner.Event("ef02-completion-v1:" + "b" * 64, "a" * 40, 1, "c" * 64, "GITHUB_AUTHENTICATED")
    assert chrome.preflight(reg) == "UNSUPPORTED_NATIVE_OWNER"
    with pytest.raises(runner.RuntimeHold, match="^UNSUPPORTED_NATIVE_OWNER$"):
        chrome.local_chat(binding)
    with pytest.raises(runner.RuntimeHold, match="^UNSUPPORTED_NATIVE_OWNER$"):
        chrome.send(evt, reg)

    # Strict operational and enrollment paths still reject broad root/parent ACLs.
    with pytest.raises(handoff.HandoffBlocked, match="^HANDOFF_PERMISSIONS_INVALID$"):
        ca._read_9444_config(d5, home, repo, _OPERATOR_SID)
    with pytest.raises((ca._EnrollmentHold, ca.AcquisitionBlocked), match="^OPERATOR_OWNERSHIP_UNPROVEN$"):
        ca._check_enrollment_custody(d5_env, home, _OPERATOR_SID)
    strict_owner = runner.NativeChrome9444(repo, d5_env, supervised=True)
    with pytest.raises(handoff.HandoffBlocked, match="^HANDOFF_PERMISSIONS_INVALID$"):
        strict_owner.lifecycle_snapshot()
    assert ca._assess_lifecycle_9444(repo).code == "CONFIG_UNTRUSTED"
    assert ca.assess_logon_9444(repo)["code"] == "CONFIG_UNTRUSTED"

    marker_proofs = []
    no_conflicting_holder = False

    def observe_marker(tx, marker):
        marker_proofs.append((tx.identity, marker))
        return no_conflicting_holder

    monkeypatch.setattr(ca._NativeEnrollment, "observe_marker", observe_marker, raising=False)
    # Both a conflicting holder and ABSENT with a marker must HOLD.
    marker = nested_profile / ca._MARKERS[0]
    marker.touch()
    try:
        published.clear()
        assert runner.run_supervisor(path, repo, max_ticks=1, observe_only=True, _deployment=deployment).code == "ENROLLMENT_PROFILE_LOCK_UNPROVEN"
        assert published == ["ENROLLMENT_PROFILE_LOCK_UNPROVEN"]
        assert len(marker_proofs) == int(running)
        if running:
            no_conflicting_holder = True
            marker_proofs.clear()
            published.clear()
            cdp_probes.clear()
            inventory = ca._legacy_health_inventory(d5_env, snapshot, session=1, sid=_OPERATOR_SID)[1]
            result = runner.run_supervisor(path, repo, max_ticks=1, observe_only=True, _deployment=deployment)
            assert result.code == result.chrome_health == "CHROME_OWNED" and published == ["CHROME_OWNED"]
            assert marker_proofs == [(inventory[1][0], marker)] * 2
            assert cdp_probes == [d5_env] * 2
            assert marker.is_file()

            with monkeypatch.context() as changed:
                def fail_holder_query(*_):
                    raise ca._EnrollmentHold("LEGACY_MARKER_HOLDER_UNPROVEN")
                changed.setattr(ca._NativeEnrollment, "observe_marker", fail_holder_query)
                published.clear()
                cdp_probes.clear()
                result = runner.run_supervisor(path, repo, max_ticks=1, observe_only=True, _deployment=deployment)
                assert result.code == "LEGACY_MARKER_HOLDER_UNPROVEN"
                assert published == [result.code] and cdp_probes == []

            with monkeypatch.context() as changed:
                def fail_cdp(_):
                    raise ca.AcquisitionBlocked("CDP_PROTOCOL_UNAVAILABLE")
                changed.setattr(ca, "_probe_cdp", fail_cdp)
                published.clear()
                result = runner.run_supervisor(path, repo, max_ticks=1, observe_only=True, _deployment=deployment)
                assert result.code == "CDP_PROTOCOL_UNAVAILABLE" and published == ["CDP_PROTOCOL_UNAVAILABLE"]
                assert marker.is_file()

                def unexpected_cdp(_):
                    raise RuntimeError("private native detail")
                changed.setattr(runner, "_supervisor_owner_session", lambda: (owner, deployment["desktop"]))
                changed.setattr(ca, "_probe_cdp", unexpected_cdp)
                with pytest.raises(runner.RuntimeHold, match="^CDP_PROTOCOL_UNAVAILABLE$"):
                    chrome.lifecycle_snapshot(hostops=True)

            with monkeypatch.context() as changed:
                process = snapshot["processes"][0]
                changed.setitem(process, "OwnerSid", "S-1-5-21-123-1002")
                published.clear()
                marker_proofs.clear()
                cdp_probes.clear()
                result = runner.run_supervisor(path, repo, max_ticks=1, observe_only=True, _deployment=deployment)
                assert result.code == "BROWSER_OWNERSHIP_UNPROVEN" and published == ["CHROME_OBSERVATION_HOLD"]
                assert marker_proofs == cdp_probes == []

            with monkeypatch.context() as changed:
                changed_inventory = {**snapshot, "processes": [
                    {**snapshot["processes"][0], "CreationDate": "2026-11-14T01:00:01Z"},
                ]}
                snapshots = iter((snapshot, changed_inventory))
                changed.setattr(ca, "_query_windows", lambda _: next(snapshots))
                published.clear()
                result = runner.run_supervisor(path, repo, max_ticks=1, observe_only=True, _deployment=deployment)
                assert result.code == "CHROME_OBSERVATION_CHANGED" and published == ["CHROME_OBSERVATION_HOLD"]
            no_conflicting_holder = False
    finally:
        marker.unlink()

    profile_marker = nested_profile / d5_env.profile_directory / ca._MARKERS[0]
    profile_marker.touch()
    try:
        published.clear()
        assert runner.run_supervisor(path, repo, max_ticks=1, observe_only=True, _deployment=deployment).code == "PROFILE_LOCK_HOLD"
        assert published == ["PROFILE_LOCK_HOLD"]
    finally:
        profile_marker.unlink()

    bad_session = {**deployment, "session": 2}
    assert runner.run_supervisor(path, repo, max_ticks=1, observe_only=True, _deployment=bad_session).code == "WINDOWS_OWNER_CONTEXT_UNVERIFIED"
    bad_pin = {**deployment, "config_digest": "f" * 64}
    assert runner.run_supervisor(path, repo, max_ticks=1, observe_only=True, _deployment=bad_pin).code == "LOCAL_CONFIG_CHANGED"


@pytest.mark.parametrize("running,listener,cdp_ok,state,code", [
    (False, False, False, "OFF_CLEAN_ENROLLED", "PROCESS_AND_LOCK_ABSENT"),
    (True, False, False, "RUNNING_CDP_FAULT", "CDP_LISTENER_MISSING"),
    (True, True, False, "RUNNING_CDP_FAULT", "CDP_PROTOCOL_UNAVAILABLE"),
    (True, True, True, "RUNNING_HEALTHY", "CDP_VERIFIED"),
])
def test_l1a_off_fault_and_healthy_require_independent_evidence(
        monkeypatch, tmp_path, running, listener, cdp_ok, state, code):
    env, repo, home, snapshot, events = logon_fixture(monkeypatch, tmp_path, running=running)
    if not listener:
        snapshot["listeners"] = []
    query = ca._query_windows

    def query_with_unrelated_churn(port):
        current = query(port)
        ordinary = {**owner(env, pid=500 + events.count("inventory")), "OwnerSid": _OPERATOR_SID,
                    "CreationDate": "2026-11-14T01:00:05Z",
                    "CommandLine": json.dumps([str(env.executable), "--type=renderer", "--remote-debugging-port=0"])}
        return dict(current, processes=[*current["processes"], ordinary])

    monkeypatch.setattr(ca, "_query_windows", query_with_unrelated_churn)

    def cdp(current):
        assert current == env and listener and running
        events.append("cdp")
        if not cdp_ok:
            raise ca.AcquisitionBlocked("CDP_PROTOCOL_UNAVAILABLE")
    monkeypatch.setattr(ca, "_probe_cdp", cdp)
    before_paths = set(home.rglob("*"))
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    for _ in range(2):
        result = ca._assess_lifecycle_9444(repo)
        assert (result.state, result.code, result.status) == (state, code, "HOLD")
        assert result.native_adapter == "BLOCKED_NOT_DEPLOYED"
    assert events.count("inventory") == 4
    assert events.count("cdp") == (4 if listener else 0)
    assert set(home.rglob("*")) == before_paths
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before
    assert json.loads(env.config_path.read_text())["allow_launch"] is False
    assert not ca._NativeEnrollment.instances


@pytest.mark.parametrize("profile_switch", [False, True])
@pytest.mark.parametrize("browser", [False, True])
def test_l1a_children_hold_absence_only_when_they_claim_the_target(
        monkeypatch, tmp_path, profile_switch, browser):
    env, repo, _, snapshot, events = logon_fixture(monkeypatch, tmp_path, running=browser)
    command = [str(env.executable), "--type=renderer"]
    if profile_switch:
        command.append(f"--user-data-dir={env.user_data_dir}")
    snapshot["processes"].append({**owner(env, pid=456), "OwnerSid": _OPERATOR_SID,
        "CreationDate": "2026-11-14T01:00:00Z", "CommandLine": json.dumps(command)})
    monkeypatch.setattr(ca, "_probe_cdp", lambda current: events.append("cdp"))
    result = ca._assess_lifecycle_9444(repo)
    expected = "PROFILE_LOCK_OR_IDENTITY_UNPROVEN" if profile_switch else "OFF_CLEAN_ENROLLED"
    assert result.state == ("RUNNING_HEALTHY" if browser else expected)
    assert events.count("cdp") == (2 if browser else 0)


@pytest.mark.parametrize("marker", ca._MARKERS)
@pytest.mark.parametrize("location", ["root", "profile"])
def test_l1a_lock_at_either_profile_location_requires_native_holder(
        monkeypatch, tmp_path, marker, location):
    env, repo, _, _, events = logon_fixture(monkeypatch, tmp_path)
    directory = env.user_data_dir if location == "root" else env.user_data_dir / env.profile_directory
    path = directory / marker
    path.write_bytes(b"private lock; never remove or parse")
    result = ca._assess_lifecycle_9444(repo)
    assert (result.state, result.code) == ("PROFILE_LOCK_OR_IDENTITY_UNPROVEN", "PROFILE_LOCK_HOLD")
    assert result.dependency == "WINDOWS_PROFILE_LOCK_HOLDER_REQUIRED"
    assert path.read_bytes() == b"private lock; never remove or parse"
    assert "inventory" not in events


@pytest.mark.parametrize("case,state", [
    ("foreign_pid", "FOREIGN_PORT_OWNER"), ("foreign_address", "FOREIGN_PORT_OWNER"),
    ("foreign_profile", "FOREIGN_PORT_OWNER"), ("wrong_port", "INVENTORY_UNAVAILABLE"),
    ("unknown_sid", "PROFILE_LOCK_OR_IDENTITY_UNPROVEN"),
    ("unknown_session", "PROFILE_LOCK_OR_IDENTITY_UNPROVEN"),
    ("wrong_session", "PROFILE_LOCK_OR_IDENTITY_UNPROVEN"),
    ("unknown_creation", "PROFILE_LOCK_OR_IDENTITY_UNPROVEN"),
    ("duplicate_pid", "PROFILE_LOCK_OR_IDENTITY_UNPROVEN"),
    ("duplicate_listener", "PROFILE_LOCK_OR_IDENTITY_UNPROVEN"),
    ("same_profile_9333", "PROFILE_LOCK_OR_IDENTITY_UNPROVEN"),
    ("unparseable", "PROFILE_LOCK_OR_IDENTITY_UNPROVEN"),
])
def test_l1a_foreign_unknown_or_9333_evidence_never_proves_health_or_off(
        monkeypatch, tmp_path, case, state):
    env, repo, home, snapshot, events = logon_fixture(monkeypatch, tmp_path, running=True)
    proc, row = snapshot["processes"][0], snapshot["listeners"][0]
    if case == "foreign_pid":
        row["OwningProcess"] = 999
    elif case == "foreign_address":
        row["LocalAddress"] = "0.0.0.0"
    elif case == "foreign_profile":
        other = home / "AI-Commerce" / "Other-Profile"
        other.mkdir()
        proc["CommandLine"] = json.dumps([a.replace(str(env.user_data_dir), str(other)) for a in env.command()])
    elif case == "wrong_port":
        row["LocalPort"] = 9333
    elif case in {"unknown_sid", "unknown_session", "unknown_creation"}:
        proc[{"unknown_sid": "OwnerSid", "unknown_session": "SessionId",
              "unknown_creation": "CreationDate"}[case]] = None
    elif case == "wrong_session":
        proc["SessionId"] = 2
    elif case == "duplicate_pid":
        snapshot["processes"].append(dict(proc))
    elif case == "duplicate_listener":
        snapshot["listeners"].append(dict(row))
    elif case == "same_profile_9333":
        snapshot["listeners"] = []
        proc["CommandLine"] = json.dumps([
            a.replace("--remote-debugging-port=9444", "--remote-debugging-port=9333") for a in env.command()])
    else:
        proc["CommandLine"] = "unparseable private arguments"
    result = ca._assess_lifecycle_9444(repo)
    assert result.state == state and result.status == "HOLD"
    assert result.observation is None and result.dependency
    assert events.count("inventory") == 1  # No CDP access or retry on unknown ownership.


@pytest.mark.parametrize("case", ["timeout", "partial", "null_rows", "non_windows", "ci"])
def test_l1a_unavailable_inventory_never_proves_off(monkeypatch, tmp_path, case):
    _, repo, _, snapshot, events = logon_fixture(monkeypatch, tmp_path)
    if case == "timeout":
        def unavailable(port):
            raise TimeoutError("private arguments/token")
        monkeypatch.setattr(ca, "_query_windows", unavailable)
    elif case == "partial":
        snapshot.pop("processes")
    elif case == "null_rows":
        snapshot.update(processes=None, listeners=None)
    elif case == "non_windows":
        ca.os.name = "posix"
    else:
        ca.os.environ["GITHUB_ACTIONS"] = "true"
    result = ca._assess_lifecycle_9444(repo)
    assert result.state == "INVENTORY_UNAVAILABLE" and result.dependency
    assert result.status == "HOLD" and result.observation is None
    assert events.count("inventory") <= 1


@pytest.mark.parametrize("relative", _PRIOR_9444_CONFIGS)
@pytest.mark.parametrize("link", ["symlink", "reparse"])
def test_l1a_every_registry_path_refuses_links(monkeypatch, tmp_path, relative, link):
    import stat
    import types
    _, repo, home, _, events = logon_fixture(monkeypatch, tmp_path, enrolled=False)
    target = home / "AI-Commerce" / relative
    original = Path.lstat
    def lstat(path, *args, **kwargs):
        if path == target:
            return types.SimpleNamespace(st_file_attributes=0x400,
                st_mode=stat.S_IFLNK if link == "symlink" else stat.S_IFREG)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "lstat", lstat)
    assert ca._assess_lifecycle_9444(repo).state == "CONFIG_NOT_ENROLLED"
    assert_logon_hold(ca.assess_logon_9444(repo), "CONFIG_UNTRUSTED")
    assert_enrollment_hold(ca.assess_existing_9444(repo), "ENROLLMENT_PATH_UNSAFE")
    assert events == []


@pytest.mark.parametrize("case", ["missing", "bad_json", "wrong_port", "unsigned", "owner_acl", "lock"])
def test_l1a_invalid_config_or_unproven_custody_is_typed_hold(monkeypatch, tmp_path, case):
    from ai_commerce.remote import local_completion_handoff
    env, repo, home, _, events = logon_fixture(monkeypatch, tmp_path)
    if case == "missing":
        env.config_path.unlink()
    elif case == "bad_json":
        env.config_path.write_text("invalid private config")
    elif case == "wrong_port":
        env.config_path.write_text(env.config_path.read_text().replace(":9444", ":9333"))
    elif case == "unsigned":
        def unsigned(current):
            raise ca.AcquisitionBlocked("CHROME_EXECUTABLE_UNTRUSTED")
        monkeypatch.setattr(ca, "_verify_google_chrome", unsigned)
    elif case == "owner_acl":
        def unproven(path):
            raise local_completion_handoff.HandoffBlocked("private identity/ACL")
        monkeypatch.setattr(local_completion_handoff, "_private_identity", unproven)
    else:
        (env.user_data_dir / "SingletonLock").write_bytes(b"do not remove")
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    result = ca._assess_lifecycle_9444(repo)
    assert result.state in {"CONFIG_NOT_ENROLLED", "PROFILE_LOCK_OR_IDENTITY_UNPROVEN"}
    assert result.status == "HOLD" and result.dependency and result.observation is None
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before
    assert "inventory" not in events
    assert str(home) not in repr(result) and _OPERATOR_SID not in repr(result)


@pytest.mark.parametrize("change", ["process", "lock", "config", "inventory_failure", "cdp"])
def test_l1a_changed_lifecycle_evidence_discards_private_observation(monkeypatch, tmp_path, change):
    env, repo, _, snapshot, _ = logon_fixture(monkeypatch, tmp_path, running=change == "cdp")
    monkeypatch.setattr(ca, "_probe_cdp", lambda current: None)
    original = ca._lifecycle_9444_observation
    calls = []
    def observe(checkout):
        calls.append("read")
        if len(calls) == 2:
            if change == "process":
                snapshot["processes"] = [{**owner(env), "OwnerSid": _OPERATOR_SID,
                    "CreationDate": "2026-11-14T01:00:00Z", "CommandLine": json.dumps(env.command())}]
            elif change == "lock":
                (env.user_data_dir / "SingletonLock").write_bytes(b"new lock")
            elif change == "config":
                env.config_path.write_text(env.config_path.read_text().replace('"allow_launch": false',
                                                                              '"allow_launch": true'))
            else:
                def unavailable(*args):
                    raise TimeoutError("private evidence")
                monkeypatch.setattr(ca, "_probe_cdp" if change == "cdp" else "_query_windows", unavailable)
        return original(checkout)
    monkeypatch.setattr(ca, "_lifecycle_9444_observation", observe)
    result = ca._assess_lifecycle_9444(repo)
    assert (result.state, result.code, result.status) == ("UNKNOWN_EFFECT", "OBSERVATION_CHANGED", "HOLD")
    assert result.observation is None and calls == ["read", "read"]
    assert not ca._NativeEnrollment.instances


@pytest.fixture
def clean_9444(monkeypatch, tmp_path):
    from ai_commerce.remote import local_completion_handoff, local_wake_entry

    local = tmp_path / "Local App Data"
    directory = local / "AI-Commerce" / "WakeHub-9444-Clean"
    (directory / "Default").mkdir(parents=True)
    files = tmp_path / "Program Files"
    exe = files / "Google" / "Chrome" / "Application" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected native effect")

    monkeypatch.setattr(ca, "os", SimpleNamespace(name="nt", environ={"GITHUB_TOKEN": "private"},
                                                scandir=os.scandir))
    monkeypatch.setattr(ca.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(ca, "_interactive_session", lambda: 7)
    monkeypatch.setattr(ca, "_native_local_app_data", lambda: local)
    monkeypatch.setattr(ca, "_native_known_folder", lambda folder: files)
    monkeypatch.setattr(local_wake_entry, "_windows_process_sid", lambda: _OPERATOR_SID)
    monkeypatch.setattr(local_completion_handoff, "_private_identity", forbidden)
    monkeypatch.setattr(ca, "_clean_supervisor_slot", nullcontext)
    monkeypatch.setattr(ca, "_clean_pending", lambda name: False)
    monkeypatch.setattr(ca, "_clean_inventory", lambda *args: ("ABSENT", None))
    monkeypatch.setattr(ca, "_verify_google_chrome", lambda target: None)
    monkeypatch.setattr(ca.subprocess, "run", forbidden)
    monkeypatch.setattr(ca.subprocess, "Popen", forbidden)
    monkeypatch.setattr(local_wake_entry, "send_one", forbidden)
    return ca._clean_operator()


@pytest.mark.parametrize("operation", [ca.ensure_clean_9444, ca.install_clean_9444_autostart])
def test_clean_9444_native_gates_precede_process_and_task_access(clean_9444, monkeypatch, operation):
    assert operation()["code"] == "OPT_IN_REQUIRED"
    assert operation(opt_in=1)["code"] == "OPT_IN_REQUIRED"
    monkeypatch.setattr(ca, "_interactive_session", lambda: 0)
    assert operation(opt_in=True)["code"] == "ENROLLMENT_IDENTITY_UNPROVEN"

    def elevated():
        raise ca.AcquisitionBlocked("ELEVATED_CHROME_DISALLOWED")

    monkeypatch.setattr(ca, "_interactive_session", elevated)
    assert operation(opt_in=True)["code"] == "ELEVATED_CHROME_DISALLOWED"
    ca.os.environ["CI"] = "true"
    assert operation(opt_in=True)["code"] == "LOCAL_OPERATOR_ONLY"


@pytest.mark.parametrize("case", ["missing", "file", "inaccessible", "junction"])
def test_clean_9444_profile_holds_precede_native_effects(clean_9444, monkeypatch, case):
    root = clean_9444[0] / "AI-Commerce"
    profile = root / ca._CLEAN_9444_PROFILE / "Default"
    if case in {"missing", "file"}:
        profile.rmdir()
        if case == "file":
            profile.touch()
    elif case == "inaccessible":
        def scandir(path):
            if path == profile:
                raise PermissionError("private directory")
            return os.scandir(path)

        monkeypatch.setattr(ca.os, "scandir", scandir)
    else:
        lstat = type(profile).lstat

        def junction(path):
            assert root not in path.parents
            if path == root:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return lstat(path)

        monkeypatch.setattr(type(profile), "lstat", junction)

    for operation in (ca.ensure_clean_9444, ca.install_clean_9444_autostart):
        assert operation(opt_in=True) == {"status": "HOLD", "code": "PROFILE_UNAVAILABLE"}


@pytest.mark.parametrize("code", ["UNKNOWN_EFFECT", "FOREIGN_PORT_OWNER", "PROFILE_IN_USE", "PROFILE_LOCKED"])
def test_clean_9444_install_holds_before_registration(clean_9444, monkeypatch, code):
    def foreign(*args):
        raise ca._Clean9444Hold("FOREIGN_PORT_OWNER")

    if code == "UNKNOWN_EFFECT":
        monkeypatch.setattr(ca, "_clean_pending", lambda name: name == "LaunchPending")
    elif code == "FOREIGN_PORT_OWNER":
        monkeypatch.setattr(ca, "_clean_inventory", foreign)
    elif code == "PROFILE_IN_USE":
        monkeypatch.setattr(ca, "_clean_inventory", lambda *args: ("OWNED", None))
    else:
        local = clean_9444[0]
        (local / "AI-Commerce" / ca._CLEAN_9444_PROFILE / "Default" / "lockfile").touch()
    assert ca.install_clean_9444_autostart(opt_in=True) == {"status": "HOLD", "code": code}


def test_clean_9444_task_is_triggerless_and_uses_a_no_console_launcher(clean_9444, monkeypatch):
    owner = clean_9444
    local = owner[0]
    target, candidates = ca._clean_target(owner)
    powershell = local / "PowerShell" / "7" / "pwsh.exe"
    monkeypatch.setattr(ca, "_powershell", lambda: powershell)
    calls = []
    replies = iter(("ENROLLED", "ALREADY_ENROLLED", "STARTED", "AUTOSTART_NOT_ENROLLED",
                    "AUTOSTART_CONFLICT", "private diagnostic"))

    def run(args, **kwargs):
        calls.append((args, kwargs["env"]))
        assert "GITHUB_TOKEN" not in kwargs["env"]
        return SimpleNamespace(returncode=0, stdout=next(replies).encode("ascii"))

    monkeypatch.setattr(subprocess, "run", run)
    assert ca.install_clean_9444_autostart(opt_in=True) == {"status": "ENROLLED", "code": "ENROLLED"}
    assert ca._clean_task(owner, target, candidates, install=False) == "ALREADY_ENROLLED"
    assert ca.ensure_clean_9444(opt_in=True) == {"status": "STARTED", "code": "CDP_VERIFIED"}
    for code in ("AUTOSTART_NOT_ENROLLED", "AUTOSTART_CONFLICT", "AUTOSTART_RUNTIME_UNAVAILABLE"):
        assert ca._clean_task(owner, target, candidates, install=False) == code

    (install_args, install_env), (read_args, read_env), (launcher_args, _) = calls[:3]
    assert launcher_args[:6] == [str(powershell), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command"]
    for env in (install_env, read_env):
        assert env["AI_COMMERCE_TASK_POWERSHELL"] == str(powershell)
        assert env["AI_COMMERCE_TASK_SESSION"] == "7"
        assert env["AI_COMMERCE_TASK_HISTORICAL_WORKDIR"] == ""
        arguments = env["AI_COMMERCE_TASK_ARGUMENTS"]
        assert arguments.startswith("-I -B -S -c ")
        assert "creationflags=subprocess.CREATE_NO_WINDOW" in arguments
        if os.name == "nt":
            assert repr(launcher_args) in ca._commandline_argv("pythonw.exe " + arguments)[5]
        assert Path(env["AI_COMMERCE_TASK_GUI"]).name == "pythonw.exe"
    install_script = install_args[-1]
    assert "Triggers.Create" not in install_script and "PT1M" not in install_script
    assert "return $registered.Definition.Triggers.Count -eq 0 -and" in install_script
    assert "$expected.Settings.MultipleInstances = 2" in install_script
    assert "$expected.Principal.LogonType = 3" in install_script
    assert "$expected, 50, $sid, $null, 3, $null" in install_script
    assert install_script.count(".RegisterTaskDefinition(") == 1
    assert ".RegisterTaskDefinition(" not in read_args[-1] and ".RunEx(" not in read_args[-1]
    assert "Get-Acl" not in launcher_args[-1]
    assert "Stop-Process" not in launcher_args[-1] and "/json/list" not in launcher_args[-1]
    assert "Test-PowerShell77" not in ca._CLEAN_9444_TASK_MIGRATION


def test_clean_9444_runex_rejects_a_pin_for_a_different_runtime(clean_9444, monkeypatch):
    owner = clean_9444
    target, candidates = ca._clean_target(owner)
    shell = owner[0] / "PowerShell" / "7" / "pwsh.exe"
    selected = shell
    monkeypatch.setattr(ca, "_demand_powershell", lambda *args: selected)
    gui, arguments = ca._clean_demand_action(shell, ca._clean_launcher(owner, target, candidates))
    pin = ca._clean_demand_action_pin(gui, arguments)
    calls = []

    def transport(args, *, env, **kwargs):
        calls.append(args[-1])
        assert env["AI_COMMERCE_TASK_ARGUMENTS"] == arguments and env["AI_COMMERCE_TASK_GUI"] == str(gui)
        if env["AI_COMMERCE_TASK_ATTEST_READY"] == "1":
            return SimpleNamespace(returncode=0, stdout=b"ALREADY_ENROLLED")
        return SimpleNamespace(returncode=0, stdout=b"START_REQUESTED")

    monkeypatch.setattr(subprocess, "run", transport)
    assert ca._clean_task(owner, target, candidates, install=False, action_pin=pin) == "ALREADY_ENROLLED"
    selected = shell.parent.parent / "7.7" / "pwsh.exe"
    assert ca._clean_task(owner, target, candidates, install=False, action_pin=pin) == "AUTOSTART_CONFLICT"
    assert ca._clean_task(owner, target, candidates, install=False, start=True, action_pin=pin) == "AUTOSTART_CONFLICT"
    assert calls == [ca._CLEAN_9444_TASK_READ_SCRIPT]
    selected = shell
    assert ca._clean_task(owner, target, candidates, install=False, start=True, action_pin=pin) == "START_REQUESTED"
    assert calls == [ca._CLEAN_9444_TASK_READ_SCRIPT, ca._CLEAN_9444_TASK_SCRIPT]


@pytest.mark.parametrize(("failure", "diagnostic"), [
    (SimpleNamespace(returncode=1, stdout=b"private output"), "EXIT_NONZERO"),
    (SimpleNamespace(returncode=0, stdout=b"\xffprivate output"), "DECODE_INVALID"),
    (SimpleNamespace(returncode=0, stdout=b"private output"), "RESULT_INVALID"),
    (subprocess.TimeoutExpired("private command", 25), "TIMEOUT"),
])
@pytest.mark.parametrize("start", [False, True])
def test_project_demand_transport_reports_only_fixed_codes(clean_9444, monkeypatch, capsys,
                                                           start, failure, diagnostic):
    owner = clean_9444
    clean, candidates = ca._clean_target(owner)
    target = ca._ConfiguredDemandTarget(clean.executable, clean.user_data_dir, clean.profile_directory,
                                        clean.endpoint, clean.port, owner[0] / "config.json", "a" * 64)
    shell = owner[0] / "PowerShell" / "7" / "pwsh.exe"
    gui, arguments = ca._clean_demand_action(shell, ca._clean_launcher(owner, target, candidates))
    pin = ca._clean_demand_action_pin(gui, arguments)
    choose = Mock(return_value=(shell,))
    monkeypatch.setattr(ca, "_trusted_powershells", choose)
    monkeypatch.setattr(ca, "_clean_supervisor_task_pins", dict)
    transport = Mock(side_effect=failure) if isinstance(failure, Exception) else Mock(return_value=failure)
    monkeypatch.setattr(subprocess, "run", transport)
    with pytest.raises(ca._Clean9444Hold, match="^AUTOSTART_RUNTIME_UNAVAILABLE$"):
        ca._clean_task(owner, target, candidates, install=False, start=start, selected_shell=shell)
    assert ca._clean_task(owner, target, candidates, install=False, action_pin="f" * 64,
                          selected_shell=shell) == "AUTOSTART_CONFLICT"
    transport.assert_not_called()

    options = {} if start else {"selected_shell": shell}
    assert ca._clean_task(owner, target, candidates, install=False, start=start, action_pin=pin, **options) == (
        "UNKNOWN_EFFECT" if start else "AUTOSTART_RUNTIME_UNAVAILABLE")
    assert choose.call_args_list == ([call(first_only=True)] if start else [])
    assert transport.call_args.args[0][0] == str(shell)
    assert transport.call_args.kwargs["env"]["AI_COMMERCE_TASK_ARGUMENTS"] == arguments
    assert capsys.readouterr().err == f"PROJECT_DEMAND_TRANSPORT {'START' if start else 'READ'} {diagnostic}\n"


@pytest.mark.skipif(os.name != "nt", reason="Uses the selected native PowerShell and pythonw")
def test_configured_demand_pythonw_terminal_results_and_module_resolution(monkeypatch):
    shell, = ca._trusted_powershells(first_only=True)
    monkeypatch.setenv("AI_COMMERCE_FIXTURE_SECRET", "test-only")
    monkeypatch.setenv("PSModulePath", r"C:\UserModuleFixture")
    monkeypatch.setattr(ca, "_PROJECT_LAUNCHER_CHILD_SECONDS", 12)
    # A benign child exercises the generated Task Scheduler argv and the exact
    # configured module assignment without touching a task, profile or registry.
    commands = ", ".join("'" + name + "'" for name in ca._PROJECT_LAUNCHER_COMMANDS)
    preflight = r"""
$ErrorActionPreference = 'Stop'
$names = @(Get-Command -CommandType Cmdlet, Function -ErrorAction Stop -Name (@(""" + commands + r""")))
if ($names.Count -ne 5 -or $env:AI_COMMERCE_FIXTURE_SECRET -or
    $env:PSModulePath.Contains('UserModuleFixture') -or
    ('single''quote and "double" and C:\path with spaces\quoted' -cne
     ('single' + [char]39 + 'quote and ' + [char]34 + 'double' + [char]34 + ' and C:\path with spaces\quoted'))) {
    exit 9
}
"""
    prespawn = ca._PROJECT_LAUNCHER_PRESPAWN
    uncertain = ca._PROJECT_LAUNCHER_UNCERTAIN

    def run(child, body):
        gui, arguments = ca._clean_demand_action(child, ca._PROJECT_LAUNCHER_MODULE_PATH + "\n" + body)
        assert gui.name == "pythonw.exe"
        action = subprocess.list2cmdline([str(gui)]) + " " + arguments
        assert len(action.encode("utf-16-le")) // 2 < 32767
        result = subprocess.run(action, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                                timeout=20, check=False)
        assert (result.stdout, result.stderr) == (b"", b"")
        return result.returncode

    for body, expected in (
        (preflight + "'STARTED'", 0),
        ("'REUSE'", 0),
        ("'PROFILE_LOCKED'", prespawn["PROFILE_LOCKED"]),
        ("'STARTED'; exit 7", uncertain["PROJECT_LAUNCHER_CHILD_FAILED"]),
        ("'UNKNOWN_EFFECT'", uncertain["PROJECT_LAUNCHER_UNKNOWN_EFFECT"]),
        ("'STARTED'; 'private fixture output'", uncertain["PROJECT_LAUNCHER_RESULT_INVALID"]),
        ("'x' * 200; [Console]::Error.WriteLine('private fixture error')",
         uncertain["PROJECT_LAUNCHER_RESULT_INVALID"]),
        ("$null", uncertain["PROJECT_LAUNCHER_RESULT_INVALID"]),
        ("Start-Sleep -Seconds 60", uncertain["PROJECT_LAUNCHER_TIMEOUT"]),
    ):
        assert run(shell, body) == expected
    missing = shell.with_name("AI-Commerce-Fixture-Does-Not-Exist.exe")
    assert not missing.exists()
    assert run(missing, "'STARTED'") == prespawn["PROJECT_LAUNCHER_TRANSPORT_UNAVAILABLE"]


@pytest.mark.skipif(os.name != "nt", reason="Hashes the Windows task argument image")
def test_previous_configured_and_legacy_demand_action_arguments_remain_exact():
    owner = (Path(r"C:\Owner"), 7, "S-1-5-21-41")
    chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    shell = Path(r"C:\Program Files\PowerShell\7\pwsh.exe")
    profile = owner[0] / "AI-Commerce" / "Selected-9444"
    fixed = ca._ChromeTarget(chrome, profile, "Default", "http://127.0.0.1:9444", 9444)
    configured = ca._ConfiguredDemandTarget(chrome, profile, "Default", fixed.endpoint, fixed.port,
                                            profile.parent / "chrome.json", "a" * 64)
    _, previous = ca._clean_demand_action(
        shell, ca._clean_launcher(owner, configured, (chrome,), previous_configured=True))
    _, legacy = ca._clean_demand_action(shell, ca._clean_launcher(owner, fixed, (chrome,)))
    gui, current = ca._clean_demand_action(shell, ca._clean_launcher(owner, configured, (chrome,)))
    assert hashlib.sha256(previous.encode()).hexdigest() == (
        "76bdabd2365b34ec0f72c5ad0d3bdf4699d21a2a678d2fa6a20522561181a045")
    assert hashlib.sha256(legacy.encode()).hexdigest() == (
        "5dc6cf193058b28247ce5d74135e230a836e73e90dfa554b210c8e06890d4033")
    assert ca._clean_demand_action_pin(gui, current) != ca._clean_demand_action_pin(gui, previous)


@pytest.mark.parametrize("case, expected", [
    ("terminal-failure", "FAILED"), ("completed", "SUCCESS"), ("launch-failure", "FAILED"),
    ("covered-empty", "NO_INVOCATION"), ("history-missing", "UNKNOWN"),
    ("last-result-only", "AMBIGUOUS"), ("other-task", "AMBIGUOUS"),
    ("other-action", "AMBIGUOUS"), ("multiple-instances", "AMBIGUOUS"),
    ("no-task-completion", "AMBIGUOUS"), ("registration-changed", "AMBIGUOUS"),
])
def test_project_setup_operational_history_offline(case, expected):
    shell = shutil.which("pwsh")
    if not shell or os.name != "nt":
        pytest.skip("Windows PowerShell 7 path semantics required")
    task_path = r"\AI-Commerce-WakeHub-9444-Clean-S-1-5-21-1-2-3-1001"
    instance = "{0a3d22f2-e85d-4c8f-a1f3-53fcd496b4dd}"
    other = "{0c4e1575-c4f7-48e7-ae2d-ee245a76e6f3}"
    action = r"C:\Synthetic Python\pythonw.exe"
    after, second = 134200000000000000, 10_000_000
    result = 0 if case == "completed" else 1
    last_run = after + second

    def event(event_id, ordinal, event_name, fields, *, guid=instance, task=task_path):
        payload = {"TaskName": task, **fields}
        data = "".join(f'<Data Name="{name}">{value}</Data>' for name, value in payload.items())
        correlation = f' ActivityID="{guid}"' if guid else ""
        xml = (f'<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">'
               f'<System><EventID>{event_id}</EventID><Correlation{correlation}/></System>'
               f'<EventData Name="{event_name}">{data}</EventData></Event>')
        return {"xml": xml, "ordinal": ordinal, "ticks": after + (ordinal - 99) * second // 2}

    rows = [
        event(110, 100, "TaskRunEvent", {"InstanceId": instance}),
        event(100, 101, "TaskStartEvent", {"InstanceId": instance}),
        event(129, 102, "CreatedTaskProcess", {"Path": action, "ProcessID": 2222, "Priority": 7}, guid=None),
        event(200, 103, "ActionStart", {"ActionName": action, "TaskInstanceId": instance, "EnginePID": 1234}),
        event(201, 104, "ActionSuccess", {"ActionName": action, "TaskInstanceId": instance, "ResultCode": result}),
        event(102, 105, "TaskSuccessEvent", {"InstanceId": instance}),
    ]
    if case == "launch-failure":
        rows[2:5] = [event(203, 104, "ActionLaunchFailure", {
            "ActionName": action, "TaskInstanceId": instance, "ResultCode": result,
        })]
    elif case in {"covered-empty", "last-result-only", "history-missing"}:
        rows = []
        if case != "last-result-only":
            last_run = after - second
    elif case == "other-task":
        rows = [event(110, 100, "TaskRunEvent", {"InstanceId": instance}, task=r"\Unrelated")]
    elif case == "other-action":
        rows[4] = event(201, 104, "ActionSuccess", {
            "ActionName": r"C:\Other\pythonw.exe", "TaskInstanceId": instance, "ResultCode": result,
        })
    elif case == "multiple-instances":
        rows.append(event(110, 106, "TaskRunEvent", {"InstanceId": other}, guid=other))
    elif case == "no-task-completion":
        rows.pop()
    elif case == "registration-changed":
        rows.append(event(140, 106, "TaskUpdatedEvent", {}, guid=None))

    inspection = ca._CLEAN_9444_PROJECT_TASK
    start = inspection.index("function Test-ProjectTaskPath(")
    end = inspection.index("\nfunction ", start + 1)
    script = (inspection[start:end] + "\n" + ca._hostops_personal._PROJECT_SETUP_OPERATIONAL_LOG_FUNCTIONS + r"""
$ErrorActionPreference = 'Stop'
$events = @(foreach ($row in $fixture.Rows) {
    Convert-ProjectSetupEvent $row.xml $fixture.Task $row.ticks $row.ordinal
})
Get-ProjectSetupHistoryOutcome $events $fixture.Covered $fixture.After $fixture.WindowEnd `
    $fixture.LastRun $fixture.LastResult $fixture.Action
""")
    fixture = json.dumps(dict(Rows=rows, Task=task_path, Covered=case != "history-missing", After=after,
                              WindowEnd=after + 40 * second, LastRun=last_run, LastResult=result, Action=action))
    invocation = "$fixture = '" + fixture.replace("'", "''") + "' | ConvertFrom-Json\n" + script
    run = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", invocation],
                         capture_output=True, text=True, timeout=20, check=False)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == expected


@pytest.mark.parametrize("action", ["versioned-legacy", "versioned-demand", "unverified", "session-mismatch"])
def test_clean_9444_mixed_install_uses_attested_action(clean_9444, monkeypatch, action):
    owner = clean_9444
    target, candidates = ca._clean_target(owner)
    stable = owner[0] / "PowerShell" / "7" / "pwsh.exe"
    versioned = stable.parent.parent / "7.7" / "pwsh.exe"
    shadow = owner[0] / "PRIVATE_UNVERIFIED_IMAGE" / "pwsh.exe"
    monkeypatch.setattr(ca, "_native_operator", lambda: owner)
    monkeypatch.setattr(ca, "_trusted_powershells", lambda: (stable, versioned))
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            assert args[0] == str(stable)
            assert "Test-LegacyRegistration $registered" in args[-1]
            assert "GetSecurityDescriptor(" not in args[-1]
            assert ".RegisterTaskDefinition(" not in args[-1] and ".RunEx(" not in args[-1]
            specs = json.loads(kwargs["env"]["AI_COMMERCE_TASK_TRUSTED_POWERSHELLS"])
            assert [s["path"] for s in specs] == [str(stable), str(versioned)]
            assert all(len(s["demand_sha256"]) == 64 for s in specs)
            if action == "session-mismatch":
                return SimpleNamespace(returncode=2, stdout=b"PRIVATE_SESSION_DETAIL")
            path = versioned if action.startswith("versioned-") else shadow
            return SimpleNamespace(returncode=0, stdout=(str(path) + "\r\n").encode("utf-8"))
        return SimpleNamespace(returncode=0, stdout=b"ALREADY_ENROLLED")

    monkeypatch.setattr(subprocess, "run", run)
    if not action.startswith("versioned-"):
        with pytest.raises(ca.AcquisitionBlocked, match="^POWERSHELL_UNAVAILABLE$"):
            ca._clean_task(owner, target, candidates, install=False)
        assert len(calls) == 1
        return

    assert ca._clean_task(owner, target, candidates, install=False) == "ALREADY_ENROLLED"
    (probe, probe_kwargs), (read, read_kwargs) = calls
    assert read[0] == str(versioned)
    assert read_kwargs["env"]["AI_COMMERCE_TASK_POWERSHELL"] == str(versioned)
    assert Path(read_kwargs["env"]["AI_COMMERCE_TASK_GUI"]).name == "pythonw.exe"
    assert repr(str(versioned)) in read_kwargs["env"]["AI_COMMERCE_TASK_ARGUMENTS"]
    assert ".RegisterTaskDefinition(" not in read[-1] and ".RunEx(" not in read[-1]


@pytest.mark.skipif(os.name != "nt", reason="Native Windows historical workdir custody")
def test_historical_legacy_workdir_fails_closed(monkeypatch):
    resolved = ca._historical_legacy_workdir()
    assert resolved is not None and resolved.is_dir()
    assert resolved.parts[-3:] == ("System32", "WindowsPowerShell", "v1.0")
    monkeypatch.setattr(ca, "_no_links", lambda _path: False)
    assert ca._historical_legacy_workdir() is None
    monkeypatch.undo()
    monkeypatch.setattr(ca, "_verify_powershell_custody",
                        lambda _path: (_ for _ in ()).throw(ca.AcquisitionBlocked("POWERSHELL_UNAVAILABLE")))
    assert ca._historical_legacy_workdir() is None


def test_clean_9444_migrate_passes_script_via_utf8_stdin_with_historical_workdir(clean_9444, monkeypatch):
    owner = clean_9444
    local = owner[0]
    target, candidates = ca._clean_target(owner)
    powershell = local / "PowerShell" / "7.7" / "pwsh.exe"
    historical = local / "Windows" / "System32" / "WindowsPowerShell" / "v1.0"
    monkeypatch.setattr(ca, "_trusted_powershells", lambda: (powershell,))
    monkeypatch.setattr(ca, "_powershell", lambda: powershell)
    monkeypatch.setattr(ca, "_historical_legacy_workdir", lambda: historical)
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout=b"DEMAND_MIGRATED")

    monkeypatch.setattr(subprocess, "run", run)
    assert ca._clean_task(owner, target, candidates, install=False, migrate=True) == "DEMAND_MIGRATED"
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == str(powershell)
    assert len(subprocess.list2cmdline(args)) < 512
    assert kwargs["input"] == ca._CLEAN_9444_TASK_MIGRATION.encode("utf-8")
    assert kwargs["env"]["AI_COMMERCE_TASK_HISTORICAL_WORKDIR"] == str(historical)
    assert kwargs["env"]["AI_COMMERCE_TASK_LEGACY_ARGUMENTS"] != ""
    specs = json.loads(kwargs["env"]["AI_COMMERCE_TASK_TRUSTED_POWERSHELLS"])
    assert [s["path"] for s in specs] == [str(powershell)]


def _after_task_registration(script: str, fixture: str) -> str:
    registration = """
if (!$env:AI_COMMERCE_TASK_CONFIGURED_SHA -or !$env:AI_COMMERCE_TASK_START_SESSION) {
    $registered = Read-Registration
}
"""
    assert script.count(registration) == 1, "Expected one initial task registration read"
    # Keep overrides in the calling scope, before the operation-specific checks.
    return script.replace(registration, registration + fixture + "\n", 1)


@pytest.mark.skipif(os.name != "nt", reason="Native Windows PowerShell 7 attestation")
def test_clean_9444_task_image_and_trusted_powershell_native(tmp_path):
    real_pwsh = ca._powershell()
    real_dir = real_pwsh.parent
    historical_dir = ca._historical_legacy_workdir()
    assert historical_dir is not None and historical_dir.is_dir()
    fake_77 = tmp_path / "PowerShell" / "7.7" / "pwsh.exe"
    fake_77.parent.mkdir(parents=True)
    fake_77.write_bytes(b"unsigned placeholder")
    ps51 = historical_dir / "powershell.exe"
    cmd_exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe"
    # Verify real Test-TrustedPowerShell + Test-HistoricalLegacyWorkDir + _CLEAN_9444_TASK_IMAGE_SCRIPT.
    funcs = ca._CLEAN_9444_TASK_IMAGE_SCRIPT.split("\nfunction Read-Registration", 1)[1]
    import hashlib
    demand_args = "demand-args-real-pwsh"
    demand_sha = hashlib.sha256(demand_args.encode("utf-8")).hexdigest()
    specs = json.dumps([
        {"path": str(real_pwsh), "dir": str(real_dir), "demand_sha256": demand_sha},
        {"path": str(fake_77), "dir": str(fake_77.parent), "demand_sha256": "0" * 64},
    ])
    fixture = r"""
$ErrorActionPreference = 'Stop'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$sddl = 'O:' + $sid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')'
$action = [pscustomobject]@{
    Type = 0; Path = 'C:\Owner\pythonw.exe'; Arguments = 'demand-args-real-pwsh'; WorkingDirectory = 'C:\Owner'
}
$expected = [pscustomobject]@{
    Principal = [pscustomobject]@{ Id = 'WakeHubOwner'; UserId = $sid; LogonType = 3; RunLevel = 0 }
    Settings = [pscustomobject]@{ AllowDemandStart = $true; RestartCount = 0 }
    Actions = [pscustomobject]@{ Context = 'WakeHubOwner'; Entry = $action }
    Triggers = [pscustomobject]@{ Count = 0 }
}
$trustedPowerShellSpecs = @($env:AI_COMMERCE_TASK_TRUSTED_POWERSHELLS | ConvertFrom-Json)
$trustedPowerShellPaths = @($trustedPowerShellSpecs | ForEach-Object { [string]$_.path })
$trustedPowerShellDirs = @($trustedPowerShellSpecs | ForEach-Object { [string]$_.dir })
$installOwnerSids = @(
    'S-1-5-18', 'S-1-5-32-544',
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
)
$name = 'AI-Commerce-WakeHub-9444-Clean-' + $sid
function New-FakeTask($demand, $path, $dir, $argsText) {
    $t = [pscustomobject]@{ Type = 9; Enabled = $true; UserId = $sid
        Repetition = [pscustomobject]@{ Interval = 'PT1M' } }
    $a = [pscustomobject]@{ Type = 0; Path = $path; Arguments = $argsText; WorkingDirectory = $dir }
    $actions = [pscustomobject]@{ Count = 1; Context = 'WakeHubOwner'; Entry = $a }
    $actions | Add-Member ScriptMethod Item { $this.Entry }
    $triggers = [pscustomobject]@{ Count = [int](!$demand); Entry = $t }
    $triggers | Add-Member ScriptMethod Item { $this.Entry }
    $task = [pscustomobject]@{ Name = $name; Path = '\' + $name; Enabled = $true; State = 3; Instances = 0; Xml = 'xml'; Sddl = $sddl
        Definition = [pscustomobject]@{ Principal = $expected.Principal.PSObject.Copy()
            Settings = $expected.Settings.PSObject.Copy(); Actions = $actions; Triggers = $triggers } }
    $task | Add-Member ScriptMethod GetSecurityDescriptor { $this.Sddl }
    return $task
}
$folder = [pscustomobject]@{}
$folder | Add-Member ScriptMethod GetTask { param($n) $script:current }
"""
    body = _after_task_registration(funcs, "function Test-DemandRuntime { return $true }")
    cases = [
        ("legacy_real", False, str(real_pwsh), str(real_dir), "legacy-args", str(historical_dir), str(real_pwsh)),
        ("legacy_mixed_dir", False, str(real_pwsh), str(fake_77.parent), "legacy-args", str(historical_dir), str(real_pwsh)),
        ("legacy_historical_winps_dir", False, str(real_pwsh), str(historical_dir), "legacy-args", str(historical_dir), str(real_pwsh)),
        ("legacy_historical_winps_slash", False, str(real_pwsh), str(historical_dir) + "\\", "legacy-args", str(historical_dir), str(real_pwsh)),
        ("legacy_historical_no_env", False, str(real_pwsh), str(historical_dir), "legacy-args", "", None),
        ("legacy_historical_traversal", False, str(real_pwsh), str(historical_dir) + r"\..\v1.0", "legacy-args", str(historical_dir), None),
        ("legacy_historical_injection", False, str(real_pwsh), str(historical_dir) + "; whoami", "legacy-args", str(historical_dir), None),
        ("demand_real", True, r"C:\Owner\pythonw.exe", r"C:\Owner", demand_args, str(historical_dir), str(real_pwsh)),
        ("legacy_unsigned", False, str(fake_77), str(fake_77.parent), "legacy-args", str(historical_dir), None),
        ("legacy_ps51", False, str(ps51), str(historical_dir), "legacy-args", str(historical_dir), None),
        ("legacy_cmd", False, str(cmd_exe), str(cmd_exe.parent), "legacy-args", str(historical_dir), None),
        ("legacy_bad_dir", False, str(real_pwsh), str(tmp_path), "legacy-args", str(historical_dir), None),
        ("demand_bad_args", True, r"C:\Owner\pythonw.exe", r"C:\Owner", "tampered", str(historical_dir), None),
    ]
    for label, demand, path, workdir, args_text, hist_env, expected_out in cases:
        env = ca._child_environment()
        env.update(
            AI_COMMERCE_TASK_TRUSTED_POWERSHELLS=specs,
            AI_COMMERCE_TASK_LEGACY_ARGUMENTS="legacy-args",
            AI_COMMERCE_TASK_HISTORICAL_WORKDIR=hist_env,
            TEST_CASE_PATH=path,
            TEST_CASE_WORKDIR=workdir,
            TEST_CASE_ARGS=args_text,
        )
        script = (
            fixture
            + f"$script:current = New-FakeTask ${str(demand).lower()} $env:TEST_CASE_PATH $env:TEST_CASE_WORKDIR $env:TEST_CASE_ARGS\n"
            + "function Read-Registration" + body
        )
        res = subprocess.run([str(real_pwsh), *ca._CLEAN_POWERSHELL_FLAGS, script],
                             capture_output=True, text=True, encoding="utf-8", env=env, timeout=15)
        if expected_out is None:
            assert res.returncode == 2, f"{label}: expected exit 2, got {res.returncode} / {res.stdout!r}"
        else:
            assert res.returncode == 0 and not res.stderr, f"{label}: {res.stderr}"
            assert res.stdout.strip() == expected_out


_CLEAN_TASK_MIGRATION_FIXTURE = r"""
$ErrorActionPreference = 'Stop'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$sddl = 'O:' + $sid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')'
$action = [pscustomobject]@{
    Type = 0; Path = 'C:\Owner\pythonw.exe'; Arguments = 'demand'; WorkingDirectory = 'C:\Owner'
}
$expected = [pscustomobject]@{
    Principal = [pscustomobject]@{ Id = 'WakeHubOwner'; UserId = $sid; LogonType = 3; RunLevel = 0 }
    Settings = [pscustomobject]@{ AllowDemandStart = $true; RestartCount = 0 }
    Actions = [pscustomobject]@{ Context = 'WakeHubOwner'; Entry = $action }
    Triggers = [pscustomobject]@{ Count = 0 }
}
$localRoot = [Environment]::GetFolderPath('LocalApplicationData')
$aiRoot = Join-Path $localRoot 'AI-Commerce'
$cleanProfile = Join-Path $aiRoot 'WakeHub-9444-Clean'
$d5Profile = Join-Path $aiRoot 'D5-Chrome-9333'
$chromePath = 'C:\Program Files\Google\Chrome\Application\chrome.exe'
$historicalWorkDir = $env:TEST_HISTORICAL_WORKDIR
$env:AI_COMMERCE_TASK_PROFILE_DIR = $cleanProfile
$env:AI_COMMERCE_TASK_CHROME_EXECUTABLES = (@($chromePath) | ConvertTo-Json -Compress)
$env:AI_COMMERCE_TASK_LEGACY_ARGUMENTS = 'legacy'
$trustedPowerShellSpecs = @($env:AI_COMMERCE_TASK_TRUSTED_POWERSHELLS | ConvertFrom-Json)
$trustedPowerShellPaths = @($trustedPowerShellSpecs | ForEach-Object { [string]$_.path })
$trustedPowerShellDirs = @($trustedPowerShellSpecs | ForEach-Object { [string]$_.dir })
$installOwnerSids = @(
    'S-1-5-18', 'S-1-5-32-544',
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
)
$name = 'AI-Commerce-WakeHub-9444-Clean-' + $sid
$script:d5ScriptPath = $env:TEST_D5_SCRIPT_PATH
$script:d5RootDir = $env:TEST_D5_ROOT_DIR
$script:d5GetTaskCalls = 0
function New-FakeTask($demand, $legacyPath = $trustedPowerShellPaths[0], $legacyDir = $trustedPowerShellDirs[0]) {
    $t = [pscustomobject]@{ Type = 9; Enabled = $true; UserId = $sid
        Repetition = [pscustomobject]@{ Interval = 'PT1M' } }
    $a = if ($demand) { $action.PSObject.Copy() } else {
        [pscustomobject]@{ Type = 0; Path = $legacyPath; Arguments = 'legacy'
            WorkingDirectory = $legacyDir }
    }
    $actions = [pscustomobject]@{ Count = 1; Context = 'WakeHubOwner'; Entry = $a }
    $actions | Add-Member ScriptMethod Item { $this.Entry }
    $triggers = [pscustomobject]@{ Count = [int](!$demand); Entry = $t }
    $triggers | Add-Member ScriptMethod Item { $this.Entry }
    $task = [pscustomobject]@{ Name = $name; Path = '\' + $name; Enabled = $true; State = 3; Instances = 0; Xml = 'prior xml'
        Sddl = $sddl; Definition = [pscustomobject]@{ Principal = $expected.Principal.PSObject.Copy()
            Settings = $expected.Settings.PSObject.Copy(); Actions = $actions; Triggers = $triggers } }
    $task | Add-Member ScriptMethod GetSecurityDescriptor { $this.Sddl }
    $task | Add-Member ScriptMethod GetInstances { [pscustomobject]@{ Count = $this.Instances } }
    return $task
}
function New-FakeD5Task($enabled = $true, $state = 3, $port = '9333', $dir = $d5Profile,
                        $exePath = $chromePath, $argsOverride = $null, $workDir = $null,
                        $interval = $null, $d5Sddl = $sddl, $userId = $sid, $instances = 0) {
    $t = [pscustomobject]@{ Type = 9; Enabled = $true; UserId = $userId
        Repetition = [pscustomobject]@{ Interval = $interval; Duration = $null } }
    $argsText = if ($null -ne $argsOverride) { $argsOverride } else {
        '--remote-debugging-port=' + $port + ' --remote-debugging-address=127.0.0.1 ' +
        '--user-data-dir="' + $dir + '" --profile-directory=Default --no-first-run'
    }
    $a = [pscustomobject]@{ Type = 0; Path = $exePath; Arguments = $argsText; WorkingDirectory = $workDir }
    $actions = [pscustomobject]@{ Count = 1; Context = 'D5Owner'; Entry = $a }
    $actions | Add-Member ScriptMethod Item { $this.Entry }
    $triggers = [pscustomobject]@{ Count = 1; Entry = $t }
    $triggers | Add-Member ScriptMethod Item { $this.Entry }
    $principal = [pscustomobject]@{ Id = 'D5Owner'; UserId = $userId; LogonType = 3; RunLevel = 0; GroupId = $null }
    $task = [pscustomobject]@{ Name = 'AI-Commerce-D5-CDP-AtLogon'; Enabled = $enabled; State = $state
        Instances = $instances; Xml = '<Task><RegistrationInfo><URI>\AI-Commerce-D5-CDP-AtLogon</URI></RegistrationInfo></Task>'
        Sddl = $d5Sddl; Definition = [pscustomobject]@{ Principal = $principal
            Settings = [pscustomobject]@{}; Actions = $actions; Triggers = $triggers } }
    $task | Add-Member ScriptMethod GetSecurityDescriptor { $this.Sddl }
    $task | Add-Member ScriptMethod GetInstances { [pscustomobject]@{ Count = $this.Instances } }
    return $task
}
$script:current = New-FakeTask ($case -eq 'already')
$script:d5 = $null
$script:writes = 0
$script:d5Writes = 0
$script:values = @{}
$pwshFileArgs = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $script:d5ScriptPath + '"'
switch ($case) {
    'mixed_7_77_same_dir' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] $trustedPowerShellDirs[1]
    }
    'mixed_7_77_cross_dir' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] $trustedPowerShellDirs[0]
    }
    'legacy_77_historical_workdir' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] $historicalWorkDir
    }
    'legacy_77_historical_workdir_slash' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] ($historicalWorkDir + '\')
    }
    'legacy_historical_no_proof' {
        $env:AI_COMMERCE_TASK_HISTORICAL_WORKDIR = ''
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] $historicalWorkDir
    }
    'legacy_historical_bad_custody' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] $historicalWorkDir
    }
    'legacy_historical_traversal' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] ($historicalWorkDir + '\..\v1.0')
    }
    'legacy_historical_injection' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] ($historicalWorkDir + '; calc.exe')
    }
    'legacy_historical_wrong_owner' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] $historicalWorkDir
        $script:current.Sddl = $sddl.Replace('O:' + $sid, 'O:SY')
    }
    'legacy_historical_unsigned_pwsh' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] $historicalWorkDir
    }
    'legacy_historical_changed_state' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] $historicalWorkDir
        $script:current.State = 4
    }
    'legacy_51' {
        $script:current = New-FakeTask $false ($historicalWorkDir + '\powershell.exe') $historicalWorkDir
    }
    'pwsh_unverified' {
        $script:current = New-FakeTask $false 'C:\Caller\pwsh.exe' 'C:\Caller'
    }
    'pwsh_unsigned' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] $trustedPowerShellDirs[1]
    }
    'pwsh_wrong_workdir' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[0] 'C:\Windows\Temp'
    }
    'd5_disabled' {
        $script:d5 = New-FakeD5Task -enabled $false -state 1
    }
    'd5_disabled_active' {
        $script:d5 = New-FakeD5Task -enabled $false -state 1 -instances 1
    }
    'd5_enabled_9333_ready' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3
    }
    'd5_enabled_9333_running' {
        $script:d5 = New-FakeD5Task -enabled $true -state 4 -instances 1
    }
    'd5_enabled_quoted_chrome' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath ('"' + $chromePath + '"')
    }
    'd5_enabled_standard_acl' {
        $stdAcl = 'O:SYD:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')(A;;FR;;;AU)'
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -d5Sddl $stdAcl
    }
    'd5_pwsh_file_start_process_77' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[1] `
            -argsOverride $pwshFileArgs -workDir $historicalWorkDir
    }
    'd5_pwsh_file_direct_call_real' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] `
            -argsOverride $pwshFileArgs
    }
    'd5_pwsh_file_process_start' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] `
            -argsOverride ('-NoProfile -NonInteractive -File "' + $script:d5ScriptPath + '"')
    }
    'd5_pwsh_command_inline_chrome' {
        $inlineArgs = '-NoProfile -NonInteractive -WindowStyle Hidden -Command "Start-Process -FilePath ''' + $chromePath +
            ''' -ArgumentList @(''--remote-debugging-port=9333'',''--remote-debugging-address=127.0.0.1'',''--user-data-dir=' +
            $d5Profile + ''',''--profile-directory=Default'')"'
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] -argsOverride $inlineArgs
    }
    'd5_pwsh_command_invokes_file' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] `
            -argsOverride ('-NoProfile -NonInteractive -WindowStyle Hidden -Command "& ''' + $script:d5ScriptPath + '''"')
    }
    'd5_pwsh_and_9444_historical_workdir' {
        $script:current = New-FakeTask $false $trustedPowerShellPaths[1] $historicalWorkDir
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[1] `
            -argsOverride $pwshFileArgs -workDir $historicalWorkDir
    }
    'd5_pwsh_unqualified_path' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath 'pwsh.exe' -argsOverride $pwshFileArgs
    }
    'd5_pwsh_foreign_binary' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath 'C:\Caller\pwsh.exe' -argsOverride $pwshFileArgs
    }
    'd5_pwsh_unsigned' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[1] -argsOverride $pwshFileArgs
    }
    'd5_pwsh_winps51' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath ($historicalWorkDir + '\powershell.exe') -argsOverride $pwshFileArgs
    }
    'd5_pwsh_encoded_cmd' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] `
            -argsOverride '-NoProfile -EncodedCommand UwB0AGEAcgB0AC0AUAByAG8AYwBlAHMAcwA='
    }
    'd5_pwsh_extra_args' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] `
            -argsOverride ($pwshFileArgs + ' -Extra 1')
    }
    'd5_pwsh_malformed_args' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] `
            -argsOverride ('-NoProfile -File "' + $script:d5ScriptPath)
    }
    'd5_pwsh_missing_script' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] `
            -argsOverride ('-NoProfile -File "' + $script:d5ScriptPath + '.missing.ps1"')
    }
    'd5_pwsh_bad_workdir' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] `
            -argsOverride $pwshFileArgs -workDir 'C:\Windows\Temp'
    }
    { $_ -in @(
        'd5_pwsh_script_port_9444', 'd5_pwsh_script_wrong_port', 'd5_pwsh_script_clean_profile',
        'd5_pwsh_script_outside_ai_root', 'd5_pwsh_script_9444_contamination',
        'd5_pwsh_script_path_9444', 'd5_pwsh_script_arbitrary_cmd',
        'd5_pwsh_script_subexpr_injection', 'd5_pwsh_script_unsigned_chrome',
        'd5_pwsh_script_writable_acl', 'd5_pwsh_script_writable_parent',
        'd5_pwsh_script_tampered_sig', 'd5_pwsh_script_reparse',
        'd5_pwsh_script_race_before_write', 'd5_pwsh_script_mutated_during_write'
    ) } {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] `
            -argsOverride $pwshFileArgs
    }
    'd5_ambiguous_9444' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -port '9444'
    }
    'd5_ambiguous_pt1m' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -interval 'PT1M'
    }
    'd5_ambiguous_same_profile' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -dir $cleanProfile
    }
    'd5_ambiguous_reparse' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3
    }
    'd5_ambiguous_script' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0]
    }
    'd5_ambiguous_writable_acl' {
        $badAcl = 'O:' + $sid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')(A;;GW;;;AU)'
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -d5Sddl $badAcl
    }
    'd5_ambiguous_foreign_owner' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -userId 'S-1-5-21-9-9-9-1002'
    }
    'd5_mutated_during_write' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3
    }
    'wrong_action' { $script:current.Definition.Actions.Entry.Arguments = 'private wrong action' }
    'wrong_owner' { $script:current.Sddl = $sddl.Replace('O:' + $sid, 'O:SY') }
    'principal_alias' { $script:current.Definition.Principal.UserId = 'MicrosoftAccount\local@example.invalid' }
    'running' { $script:current.State = 4 }
    'queued' { $script:current.Instances = 1 }
    'unresolved' { $script:values.DemandMigrationRollback = 'saved' }
    'replay' {
        $script:values.DemandMigrationRollback = 'saved'
        $script:values.DemandMigrationComplete = 1
    }
}
$registry = [pscustomobject]@{}
$registry | Add-Member ScriptMethod GetValueNames { $script:values.Keys }
$registry | Add-Member ScriptMethod GetValue { param($name) $script:values[$name] }
$registry | Add-Member ScriptMethod SetValue { param($name, $value) $script:values[$name] = $value }
$registry | Add-Member ScriptMethod Flush {}
$registry | Add-Member ScriptMethod Dispose {}
$folder = [pscustomobject]@{}
$folder | Add-Member ScriptMethod GetTask {
    param($taskName)
    if ($taskName -ceq 'AI-Commerce-D5-CDP-AtLogon') {
        $script:d5GetTaskCalls++
        if ($case -eq 'd5_pwsh_script_race_before_write' -and $script:d5GetTaskCalls -eq 2) {
            [IO.File]::AppendAllText($script:d5ScriptPath, "`n# raced before write`n")
        }
        return $script:d5
    }
    if ($taskName -cne $name) { throw 'Unexpected target' }
    return $script:current
}
$folder | Add-Member ScriptMethod RegisterTaskDefinition {
    param($taskName, $definition, $flags, $user, $password, $logon, $security)
    if ($taskName -ceq 'AI-Commerce-D5-CDP-AtLogon') { $script:d5Writes++; throw 'Never mutate D5' }
    $previous = $script:current
    if ($taskName -cne $name -or $flags -ne 52 -or $user -or $logon -ne 3 -or
        $security -or $definition.Principal.UserId -cne $previous.Definition.Principal.UserId -or
        !$script:values.DemandMigrationRollback -or
        $definition.Triggers.Count -ne 0 -or $definition.Actions.Entry.Arguments -cne 'demand') {
        throw 'Unsafe migration'
    }
    $script:writes++
    $script:current = New-FakeTask $true
    $script:current.Sddl = $previous.Sddl
    $script:current.Definition.Principal.UserId = $definition.Principal.UserId
    if ($case -eq 'readback_fault') { $script:current.State = 4 }
    if ($case -eq 'd5_mutated_during_write') { $script:d5.Xml = '<Task>changed</Task>' }
    if ($case -eq 'd5_pwsh_script_mutated_during_write') {
        [IO.File]::AppendAllText($script:d5ScriptPath, "`n# mutated during write`n")
    }
}
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell task definition")
@pytest.mark.parametrize("case, code, writes, complete", [
    ("legacy", "DEMAND_MIGRATED", 1, True),
    ("mixed_7_77_same_dir", "DEMAND_MIGRATED", 1, True),
    ("mixed_7_77_cross_dir", "DEMAND_MIGRATED", 1, True),
    ("legacy_77_historical_workdir", "DEMAND_MIGRATED", 1, True),
    ("legacy_77_historical_workdir_slash", "DEMAND_MIGRATED", 1, True),
    ("legacy_historical_no_proof", "AUTOSTART_CONFLICT", 0, False),
    ("legacy_historical_bad_custody", "AUTOSTART_CONFLICT", 0, False),
    ("legacy_historical_traversal", "AUTOSTART_CONFLICT", 0, False),
    ("legacy_historical_injection", "AUTOSTART_CONFLICT", 0, False),
    ("legacy_historical_wrong_owner", "DEMAND_MIGRATED", 1, True),
    ("legacy_historical_unsigned_pwsh", "AUTOSTART_CONFLICT", 0, False),
    ("legacy_historical_changed_state", "TASK_MIGRATION_NOT_READY", 0, False),
    ("legacy_51", "AUTOSTART_CONFLICT", 0, False),
    ("pwsh_unverified", "AUTOSTART_CONFLICT", 0, False),
    ("pwsh_unsigned", "AUTOSTART_CONFLICT", 0, False),
    ("pwsh_wrong_workdir", "AUTOSTART_CONFLICT", 0, False),
    ("d5_disabled", "DEMAND_MIGRATED", 1, True),
    ("d5_disabled_active", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_enabled_9333_ready", "DEMAND_MIGRATED", 1, True),
    ("d5_enabled_9333_running", "DEMAND_MIGRATED", 1, True),
    ("d5_enabled_quoted_chrome", "DEMAND_MIGRATED", 1, True),
    ("d5_enabled_standard_acl", "DEMAND_MIGRATED", 1, True),
    ("d5_pwsh_file_start_process_77", "DEMAND_MIGRATED", 1, True),
    ("d5_pwsh_file_direct_call_real", "DEMAND_MIGRATED", 1, True),
    ("d5_pwsh_file_process_start", "DEMAND_MIGRATED", 1, True),
    ("d5_pwsh_command_inline_chrome", "DEMAND_MIGRATED", 1, True),
    ("d5_pwsh_command_invokes_file", "DEMAND_MIGRATED", 1, True),
    ("d5_pwsh_and_9444_historical_workdir", "DEMAND_MIGRATED", 1, True),
    ("d5_pwsh_unqualified_path", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_foreign_binary", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_unsigned", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_winps51", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_encoded_cmd", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_extra_args", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_malformed_args", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_missing_script", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_bad_workdir", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_port_9444", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_wrong_port", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_clean_profile", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_outside_ai_root", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_9444_contamination", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_path_9444", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_arbitrary_cmd", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_subexpr_injection", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_unsigned_chrome", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_writable_acl", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_writable_parent", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_tampered_sig", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_reparse", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_race_before_write", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_pwsh_script_mutated_during_write", "UNKNOWN_EFFECT", 1, False),
    ("d5_ambiguous_9444", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_ambiguous_pt1m", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_ambiguous_same_profile", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_ambiguous_reparse", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_ambiguous_script", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_ambiguous_writable_acl", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_ambiguous_foreign_owner", "TASK_MIGRATION_AMBIGUOUS", 0, False),
    ("d5_mutated_during_write", "UNKNOWN_EFFECT", 1, False),
    ("already", "DEMAND_ALREADY_READY", 0, False),
    ("wrong_action", "AUTOSTART_CONFLICT", 0, False),
    ("wrong_owner", "DEMAND_MIGRATED", 1, True),
    ("principal_alias", "DEMAND_MIGRATED", 1, True),
    ("running", "TASK_MIGRATION_NOT_READY", 0, False),
    ("queued", "TASK_MIGRATION_NOT_READY", 0, False),
    ("unresolved", "UNKNOWN_EFFECT", 0, False),
    ("replay", "TASK_MIGRATION_REPLAY", 0, True),
    ("readback_fault", "UNKNOWN_EFFECT", 1, False),
])
def test_clean_9444_migration_offline(case, code, writes, complete):
    real_pwsh = ca._powershell()
    historical_dir = ca._historical_legacy_workdir()
    assert historical_dir is not None and historical_dir.is_dir()
    alt_slot = "7" if real_pwsh.parent.name.casefold() == "7.7" else "7.7"
    alt_pwsh = real_pwsh.parent.parent / alt_slot / "pwsh.exe"
    specs = json.dumps([
        {"path": str(real_pwsh), "dir": str(real_pwsh.parent), "demand_sha256": "0" * 64},
        {"path": str(alt_pwsh), "dir": str(alt_pwsh.parent), "demand_sha256": "1" * 64},
    ])
    # Allocate outside pytest's tmp_path (whose directory name includes
    # test_clean_9444_migration_offline) so Get-AttestedD5Script's fail-closed
    # 9444 path-contamination check is exercised accurately for every case.
    raw_root = None
    for _ in range(8):
        candidate = tempfile.mkdtemp(prefix="d5_launcher_")
        resolved_candidate = str(Path(candidate).resolve())
        if not re.search(r"(?<![0-9])9444(?![0-9])", resolved_candidate):
            raw_root = candidate
            break
        shutil.rmtree(candidate, ignore_errors=True)
    assert raw_root is not None, "Unable to allocate clean D5 launcher temp root"
    d5_root = Path(raw_root).resolve() / "d5-launcher"
    d5_dir = d5_root / "scripts"
    script_name = "start-d5-9444.ps1" if case == "d5_pwsh_script_path_9444" else "start-d5-cdp.ps1"
    d5_script = d5_dir / script_name
    script_bodies = {
        "d5_pwsh_file_direct_call_real": (
            "$ErrorActionPreference = 'Stop'\n"
            "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
            "$profileDir = Join-Path $env:LOCALAPPDATA 'AI-Commerce\\D5-Chrome-9333'\n"
            "& $chrome '--remote-debugging-port=9333' '--remote-debugging-address=127.0.0.1' "
            "\"--user-data-dir=$profileDir\" '--profile-directory=Default' '--no-first-run'\n"
        ),
        "d5_pwsh_file_process_start": (
            "$ErrorActionPreference = 'Stop'\n"
            "$local = [Environment]::GetFolderPath('LocalApplicationData')\n"
            "$profileDir = [IO.Path]::Combine($local, 'AI-Commerce', 'D5-Chrome-9333')\n"
            "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
            "[void][Diagnostics.Process]::Start($chrome, "
            "\"--remote-debugging-port=9333 --remote-debugging-address=127.0.0.1 "
            "--user-data-dir=`\"$profileDir`\" --profile-directory=Default\")\n"
        ),
        "d5_pwsh_script_port_9444": (
            "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
            "$profileDir = Join-Path $env:LOCALAPPDATA 'AI-Commerce\\D5-Chrome-9333'\n"
            "Start-Process -FilePath $chrome -ArgumentList @('--remote-debugging-port=9444', "
            "\"--user-data-dir=$profileDir\")\n"
        ),
        "d5_pwsh_script_wrong_port": (
            "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
            "$profileDir = Join-Path $env:LOCALAPPDATA 'AI-Commerce\\D5-Chrome-9333'\n"
            "Start-Process -FilePath $chrome -ArgumentList @('--remote-debugging-port=9222', "
            "\"--user-data-dir=$profileDir\")\n"
        ),
        "d5_pwsh_script_clean_profile": (
            "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
            "$profileDir = Join-Path $env:LOCALAPPDATA 'AI-Commerce\\WakeHub-9444-Clean'\n"
            "Start-Process -FilePath $chrome -ArgumentList @('--remote-debugging-port=9333', "
            "\"--user-data-dir=$profileDir\")\n"
        ),
        "d5_pwsh_script_outside_ai_root": (
            "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
            "Start-Process -FilePath $chrome -ArgumentList @('--remote-debugging-port=9333', "
            "'--user-data-dir=C:\\Windows\\Temp\\OtherProfile')\n"
        ),
        "d5_pwsh_script_9444_contamination": (
            "# also mentions 9444\n"
            "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
            "$profileDir = Join-Path $env:LOCALAPPDATA 'AI-Commerce\\D5-Chrome-9333'\n"
            "Start-Process -FilePath $chrome -ArgumentList @('--remote-debugging-port=9333', "
            "\"--user-data-dir=$profileDir\")\n"
        ),
        "d5_pwsh_script_arbitrary_cmd": (
            "Invoke-Expression 'Write-Host hi'\n"
            "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
            "$profileDir = Join-Path $env:LOCALAPPDATA 'AI-Commerce\\D5-Chrome-9333'\n"
            "Start-Process -FilePath $chrome -ArgumentList @('--remote-debugging-port=9333', "
            "\"--user-data-dir=$profileDir\")\n"
        ),
        "d5_pwsh_script_subexpr_injection": (
            "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
            "$profileDir = Join-Path $env:LOCALAPPDATA \"AI-Commerce\\D5-$(whoami)\"\n"
            "Start-Process -FilePath $chrome -ArgumentList @('--remote-debugging-port=9333', "
            "\"--user-data-dir=$profileDir\")\n"
        ),
        "d5_pwsh_script_unsigned_chrome": (
            "$chrome = 'C:\\Caller\\chrome.exe'\n"
            "$profileDir = Join-Path $env:LOCALAPPDATA 'AI-Commerce\\D5-Chrome-9333'\n"
            "Start-Process -FilePath $chrome -ArgumentList @('--remote-debugging-port=9333', "
            "\"--user-data-dir=$profileDir\")\n"
        ),
    }
    default_d5_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
        "$profileDir = Join-Path $env:LOCALAPPDATA 'AI-Commerce\\D5-Chrome-9333'\n"
        "$existing = Get-NetTCPConnection -LocalPort 9333 -State Listen -ErrorAction SilentlyContinue\n"
        "if ($existing) { exit 0 }\n"
        "$chromeArgs = @(\n"
        "    '--remote-debugging-port=9333',\n"
        "    '--remote-debugging-address=127.0.0.1',\n"
        "    \"--user-data-dir=$profileDir\",\n"
        "    '--profile-directory=Default',\n"
        "    '--no-first-run'\n"
        ")\n"
        "Start-Process -FilePath $chrome -ArgumentList $chromeArgs\n"
    )
    try:
        d5_dir.mkdir(parents=True)
        d5_script.write_text(script_bodies.get(case, default_d5_script), encoding="utf-8")

        functions = ca._CLEAN_9444_TASK_MIGRATION.split("\nfunction Read-Registration", 1)[1]
        migration_entry = "\n$key = $null"
        # Keep real Test-TrustedPowerShell, Test-HistoricalLegacyWorkDir, AST parser, file hashing,
        # and NTFS ACL checks; only simulate synthetic non-installed 7.7 / Chrome / reparse / signature
        # OS states unavailable in hosted CI, and isolate d5_root from runner temp ancestors.
        acl_setup = r"""
$ownerRule = [Security.AccessControl.FileSystemAccessRule]::new(
    [Security.Principal.SecurityIdentifier]::new($sid), 'FullControl', 'Allow')
$sysRule = [Security.AccessControl.FileSystemAccessRule]::new(
    [Security.Principal.SecurityIdentifier]::new('S-1-5-18'), 'FullControl', 'Allow')
$admRule = [Security.AccessControl.FileSystemAccessRule]::new(
    [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'), 'FullControl', 'Allow')
function Set-ProtectedAcl($targetPath, $isFile, $addUsersWrite = $false) {
    $sec = if ($isFile) { [Security.AccessControl.FileSecurity]::new() }
           else { [Security.AccessControl.DirectorySecurity]::new() }
    $sec.SetAccessRuleProtection($true, $false)
    $sec.AddAccessRule($ownerRule)
    $sec.AddAccessRule($sysRule)
    $sec.AddAccessRule($admRule)
    if ($addUsersWrite) {
        $badRule = [Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545'), 'Write', 'Allow')
        $sec.AddAccessRule($badRule)
    }
    if ($isFile) { [IO.FileSystemAclExtensions]::SetAccessControl([IO.FileInfo]::new($targetPath), $sec) }
    else { [IO.FileSystemAclExtensions]::SetAccessControl([IO.DirectoryInfo]::new($targetPath), $sec) }
}
Set-ProtectedAcl $script:d5RootDir $false $false
Set-ProtectedAcl ([IO.Path]::GetDirectoryName($script:d5ScriptPath)) $false ($case -eq 'd5_pwsh_script_writable_parent')
Set-ProtectedAcl $script:d5ScriptPath $true ($case -eq 'd5_pwsh_script_writable_acl')
"""
        overrides = r"""
function Test-DemandRuntime { return $true }
function Open-MigrationState($write) { return $registry }
function Open-ResetJournal { return }
$realSigned = (Get-Item function:Test-SignedExecutable).ScriptBlock
function Test-SignedExecutable($path, $publisher) {
    if ($path -ieq $chromePath -and $publisher -match 'Google') { return $true }
    if ($path -ieq $trustedPowerShellPaths[1] -and $publisher -match 'Microsoft') {
        return $case -notin @('pwsh_unsigned', 'legacy_historical_unsigned_pwsh', 'd5_pwsh_unsigned')
    }
    return & $realSigned $path $publisher
}
$realTrusted = (Get-Item function:Test-TrustedPowerShell).ScriptBlock
function Test-TrustedPowerShell($path) {
    if ($path -ieq $trustedPowerShellPaths[1]) {
        return ($case -notin @('pwsh_unsigned', 'legacy_historical_unsigned_pwsh', 'd5_pwsh_unsigned')) -and
            ($path -in $trustedPowerShellPaths)
    }
    return & $realTrusted $path
}
$realCustody = (Get-Item function:Get-AttestedPathCustodySddl).ScriptBlock
function Get-AttestedPathCustodySddl($path, $allowedOwners, $expectFile = $false) {
    if ($case -eq 'legacy_historical_bad_custody' -and $path -ieq $historicalWorkDir) { return $null }
    if ($case -eq 'd5_pwsh_script_reparse' -and $path -ieq $script:d5ScriptPath) { return $null }
    $full = [IO.Path]::GetFullPath($path).TrimEnd([char]92)
    $rootPrefix = [IO.Path]::GetFullPath($script:d5RootDir).TrimEnd([char]92)
    if ($full -ieq $rootPrefix -or $full.StartsWith($rootPrefix + '\', [StringComparison]::OrdinalIgnoreCase)) {
        # Run real NTFS owner/ACL/reparse checks from the isolated test root down to the script.
        $parts = [Collections.Generic.Stack[string]]::new()
        for ($cur = $full; $cur; $cur = [IO.Path]::GetDirectoryName($cur)) {
            $parts.Push($cur)
            if ($cur -ieq $rootPrefix) { break }
        }
        $sections = [Security.AccessControl.AccessControlSections]::Owner -bor
            [Security.AccessControl.AccessControlSections]::Access
        $aceOwners = @($allowedOwners) + @('S-1-3-4')
        $leafSddl = $null
        foreach ($part in $parts) {
            $entry = Get-Item -LiteralPath $part -Force -ErrorAction Stop
            if (!$entry -or ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $null }
            $isLeaf = $part -ieq $full
            $aclObj = if ($isLeaf -and $expectFile) {
                [IO.FileSystemAclExtensions]::GetAccessControl([IO.FileInfo]$entry, $sections)
            } else {
                [IO.FileSystemAclExtensions]::GetAccessControl([IO.DirectoryInfo]$entry, $sections)
            }
            $partSddl = $aclObj.GetSecurityDescriptorSddlForm('Owner, Access')
            $sd = [Security.AccessControl.RawSecurityDescriptor]::new($partSddl)
            if (!$sd.Owner -or $sd.Owner.Value -cnotin $allowedOwners -or !$sd.DiscretionaryAcl) { return $null }
            foreach ($ace in $sd.DiscretionaryAcl) {
                if ($ace -isnot [Security.AccessControl.CommonAce]) { return $null }
                if ($ace.AceFlags -band [Security.AccessControl.AceFlags]::InheritOnly) { continue }
                if ($ace.AceType -eq [Security.AccessControl.AceType]::AccessDenied) { continue }
                if ($ace.AceType -ne [Security.AccessControl.AceType]::AccessAllowed) { return $null }
                if (($ace.AccessMask -band 0x500D0156) -and $ace.SecurityIdentifier.Value -cnotin $aceOwners) {
                    return $null
                }
            }
            if ($isLeaf) { $leafSddl = $partSddl }
        }
        return $leafSddl
    }
    return & $realCustody $path $allowedOwners $expectFile
}
"""
        if case == "d5_pwsh_script_tampered_sig":
            overrides += r"""
function Get-AuthenticodeSignature($LiteralPath) {
    if ($LiteralPath -ieq $script:d5ScriptPath) {
        return [pscustomobject]@{ Status = 'HashMismatch'; SignerCertificate = $null }
    }
    return Microsoft.PowerShell.Security\Get-AuthenticodeSignature -LiteralPath $LiteralPath
}
"""
        functions = _after_task_registration(functions, overrides)
        if case == "d5_ambiguous_reparse":
            functions = functions.replace(
                migration_entry,
                "\nfunction Test-PlainPathOrAncestors($path) { return $false }" + migration_entry,
                1,
            )
        env = ca._child_environment()
        env.update(
            AI_COMMERCE_TASK_TRUSTED_POWERSHELLS=specs,
            AI_COMMERCE_TASK_HISTORICAL_WORKDIR=str(historical_dir),
            TEST_HISTORICAL_WORKDIR=str(historical_dir),
            TEST_D5_SCRIPT_PATH=str(d5_script),
            TEST_D5_ROOT_DIR=str(d5_root),
        )
        harness_script = (
            f"$case = '{case}'\n" + _CLEAN_TASK_MIGRATION_FIXTURE + acl_setup
            + "\n$result = & {\nfunction Read-Registration" + functions.replace("; exit", "; return")
            + "\n}\n"
            + "@{ code = $result; writes = $script:writes; d5Writes = $script:d5Writes;"
              " triggersAfter = $script:current.Definition.Triggers.Count;"
              " complete = [bool]$script:values.DemandMigrationComplete;"
              " rollback = [bool]$script:values.DemandMigrationRollback } | ConvertTo-Json -Compress\n"
        )
        stdin_runner = (
            "[Console]::InputEncoding=[Text.UTF8Encoding]::new(); "
            "& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))"
        )
        result = subprocess.run(
            [str(real_pwsh), *ca._CLEAN_POWERSHELL_FLAGS, stdin_runner],
            # The offline Windows harness exceeded 15 s under 12 MT-01 workers.
            input=harness_script, capture_output=True, text=True, encoding="utf-8", env=env, timeout=45)
    finally:
        shutil.rmtree(raw_root, ignore_errors=True)
    assert result.returncode == 0 and not result.stderr, result.stderr
    observed = json.loads(result.stdout)
    assert observed == {
        "code": code, "writes": writes, "d5Writes": 0,
        "triggersAfter": 0 if writes or case == "already" else 1,
        "complete": complete,
        "rollback": bool(writes) or case in {"unresolved", "replay"},
    }


@pytest.mark.parametrize(("fault", "stage", "expected"), [
    ("prepare", "SHELL_SELECTION", "AUTOSTART_RUNTIME_UNAVAILABLE"),
    ("env", "ENV_BUILD", "PROJECT_DEMAND_TASK_UNPROVEN"),
    ("dispatch", "PROCESS_EXECUTION", "UNKNOWN_EFFECT"),
    ("timeout", "PROCESS_TIMEOUT", "UNKNOWN_EFFECT"),
    ("nonzero", "PROCESS_NONZERO", "UNKNOWN_EFFECT"),
    ("invalid", "PROCESS_INVALID_OUTPUT", "UNKNOWN_EFFECT"),
    ("forged", "NATIVE_RESULT", "UNKNOWN_EFFECT"),
    ("native", "READBACK", "UNKNOWN_EFFECT"),
])
def test_project_rebind_preserves_uncertainty_after_dispatch(fault, stage, expected, monkeypatch, tmp_path, capsys):
    owner = (tmp_path, 7, _OPERATOR_SID)
    base = tmp_path / "AI-Commerce"
    chrome = tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    target = ca._ConfiguredDemandTarget(
        chrome, base / "Selected", "Default", "http://127.0.0.1:9444", 9444, base / "chrome.json", "a" * 64,
    )
    snapshot = "B" * 64

    private = b"C:\\Private\\secret SID S-1-5-21-42"

    def choose_shell(*args, rebind):
        assert rebind
        if fault == "prepare":
            raise ca.AcquisitionBlocked(private.decode())
        return tmp_path / "pwsh.exe"

    def transport(*args, env, stderr, **kwargs):
        assert stderr == subprocess.PIPE and env["AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT"] == snapshot
        if fault == "dispatch":
            raise ca.AcquisitionBlocked(private.decode())
        if fault == "timeout":
            raise subprocess.TimeoutExpired(private.decode(), 1, stderr=private)
        diagnostic = b"PROJECT_REBIND READBACK UNKNOWN_EFFECT\r\n"
        return subprocess.CompletedProcess(
            args, int(fault == "nonzero"), private if fault == "invalid" else b"UNKNOWN_EFFECT\n",
            diagnostic if fault == "native" else diagnostic + private,
        )

    monkeypatch.setattr(ca, "_demand_powershell", choose_shell)
    pins = Mock(side_effect=ValueError(private.decode())) if fault == "env" else dict
    monkeypatch.setattr(ca, "_clean_supervisor_task_pins", pins)
    run = Mock(side_effect=transport)
    monkeypatch.setattr(ca.subprocess, "run", run)
    assert ca._clean_project_rebind(owner, target, (chrome,), snapshot=snapshot) == expected
    assert run.call_count == int(fault not in {"prepare", "env"})
    assert capsys.readouterr() == ("", f"PROJECT_REBIND {stage} {expected}\n")


@pytest.mark.parametrize("change, expected", [
    ("old-shell", "REBIND"), ("historic-owner", "REBIND"), ("metadata", "REBIND"), ("case-only", "REBIND"),
    ("current", "READY"), ("current-blocked", "REBIND"), ("current-old-gui", "REBIND"),
    ("wrong-action", "PROJECT_DEMAND_ACTION_UNPROVEN"), ("wrong-workdir", "PROJECT_DEMAND_ACTION_UNPROVEN"),
    ("wrong-profile", "PROJECT_DEMAND_ACTION_UNPROVEN"), ("wrong-port", "PROJECT_DEMAND_ACTION_UNPROVEN"),
    ("wrong-task-path", "PROJECT_DEMAND_DEFINITION_UNPROVEN"),
    ("multiple-actions", "PROJECT_DEMAND_DEFINITION_UNPROVEN"),
    ("instance", "CHROME_DEMAND_TASK_BUSY"), ("queued", "CHROME_DEMAND_TASK_BUSY"),
    ("trigger", "PROJECT_DEMAND_DEFINITION_UNPROVEN"),
    ("owner", "PROJECT_DEMAND_DEFINITION_UNPROVEN"), ("missing", "PROJECT_DEMAND_DEFINITION_UNPROVEN"),
    ("competing-task", "PROJECT_DEMAND_TASK_CONFLICT"),
    ("opaque-legacy", "PROJECT_DEMAND_CLAIM_UNRESOLVED"),
    ("opaque-legacy-idle", "READY"), ("opaque-legacy-disabled", "READY"),
    ("opaque-chrome-route", "REBIND"),
    ("opaque-chrome-route-active", "PROJECT_DEMAND_CLAIM_UNRESOLVED"),
    ("opaque-chrome-route-queued", "PROJECT_DEMAND_CLAIM_UNRESOLVED"),
    ("opaque-chrome-route-unverifiable", "PROJECT_DEMAND_CLAIM_UNRESOLVED"),
    ("selected-profile", "PROJECT_DEMAND_TASK_CONFLICT"),
    ("independent-running", "READY"), ("independent-chrome", "READY"),
    ("legacy-absent", "READY"), ("disabled-claim", "READY"),
    ("file-independent", "READY"), ("file-conflict", "PROJECT_DEMAND_TASK_CONFLICT"),
    ("disabled-running-claim", "PROJECT_DEMAND_TASK_CONFLICT"), ("unrelated-metadata", "READY"),
    ("unrelated-shell", "READY"), ("inactive-legacy-file", "READY"),
    ("supervisor-metadata", "READY"), ("supervisor-drift", "PROJECT_DEMAND_CLAIM_UNRESOLVED"),
    ("config-drift", "PROJECT_CONFIG_CONFLICT"),
    ("runtime-unavailable", "READY"), ("rebind-runtime-missing", "AUTOSTART_RUNTIME_UNAVAILABLE"),
    ("launch-pending", "UNKNOWN_EFFECT"), ("install-pending", "UNKNOWN_EFFECT"),
    ("reset-incomplete", "UNKNOWN_EFFECT"), ("reset-malformed", "UNKNOWN_EFFECT"),
    ("migration-incomplete", "UNKNOWN_EFFECT"), ("rebind-incomplete", "UNKNOWN_EFFECT"),
    ("completed-migration-metadata", "UNKNOWN_EFFECT"),
    ("native-precheck-exception", "READY"), ("native-runex-exception", "READY"),
    ("historical-result", "READY"),
    ("previous-configured", "REBIND"), ("unknown-configured", "PROJECT_DEMAND_ACTION_UNPROVEN"),
    ("completed-current", "READY"), ("completed-rebind", "PROJECT_DEMAND_ACTION_UNPROVEN"),
    ("corrupt-rebind", "UNKNOWN_EFFECT"), ("malformed-rebind", "UNKNOWN_EFFECT"),
    ("repeat-upgrades", "VERIFIED"), ("deployed-upgrades", "VERIFIED"),
])
def test_project_demand_uses_current_task_and_preserves_pending_offline(change, expected, tmp_path):
    shell = shutil.which("pwsh")
    if not shell or os.name != "nt":
        pytest.skip("Windows PowerShell 7 path semantics required")

    native = ca._CLEAN_9444_PROJECT_REBIND

    def functions(script, start, end):
        return script[script.index(start):script.index(end, script.index(start))]

    logic = (
        functions(native, "function Test-RegistrationBase", "function Test-SignedExecutable")
        + functions(native, "function Test-Registration(", "function Test-LegacyRegistration")
        + functions(native, "function Test-Ready(", "function Get-MigrationState")
        + functions(native, "function Test-DemandPending(", "\nif (!$env:AI_COMMERCE_TASK_CONFIGURED_SHA")
        + functions(native, "function Split-TaskArguments", "function Get-AttestedD5PowerShellActionResult")
        + functions(native, "function Test-9444TaskClaim", "$key = $null\n$reserved")
    )
    transaction = native[native.index("$key = $null\n$reserved"):]
    transaction = transaction.replace(
        "[Microsoft.Win32.Registry]::CurrentUser.CreateSubKey($env:AI_COMMERCE_TASK_REGISTRY)",
        "(Open-MigrationState $true)", 1,
    )
    assert "CreateSubKey" not in transaction
    transaction = re.sub(r"\bexit\b", "return", transaction)
    read = ca._CLEAN_9444_PROJECT_TASK_READ
    # Use the read image's journal guard in its own scope. The rebind and start
    # fixtures above keep the shared, unmodified guard.
    read = read[read.index("function Test-ProjectDemandJournal"):]
    read = re.sub(r"\bexit\b", "return", read)
    def assign(name, value):
        return f"{name} = '{str(value).replace(chr(39), chr(39) * 2)}'\n"

    owner = (Path(r"C:\Owner"), 7, _OPERATOR_SID)
    config = tmp_path / "project.json"
    config.write_bytes(b"synthetic selected configuration")
    profile = owner[0] / "AI-Commerce" / "Selected-9444"
    chrome = Path(r"C:\Current\Google\Chrome\Application\chrome.exe")
    fixed = ca._ChromeTarget(chrome, owner[0] / "AI-Commerce" / ca._CLEAN_9444_PROFILE,
                            "Default", "http://127.0.0.1:9444", 9444)
    old_shell = Path(r"C:\Removed Shell\pwsh.exe")
    old_candidates = (Path(r"C:\Removed Installation\Google\Chrome\Application\chrome.exe"),
                      Path(r"C:\Another\Google\Chrome\Application\chrome.exe"))
    config_pin = hashlib.sha256(config.read_bytes()).hexdigest()
    setup = assign("$env:AI_COMMERCE_TASK_CONFIGURED_PROFILE", profile)
    setup += assign("$env:AI_COMMERCE_PROJECT_DEMAND_CONFIG", config)
    setup += assign("$configPin", config_pin)
    if change in ("file-independent", "file-conflict", "inactive-legacy-file"):
        legacy_script = tmp_path / "legacy.ps1"
        port = "/Remote-Debugging-Port:9444" if change == "file-conflict" else "--remote-debugging-port=9333"
        legacy_script.write_text(
            f"& 'C:\\Missing\\Google\\Chrome\\Application\\chrome.exe' '{port}' '--user-data-dir=C:\\Old-9333'\n",
            encoding="utf-8",
        )
        setup += assign("$legacyFile", legacy_script)
        setup += assign("$legacyFileArguments", f'-NoProfile -File "{legacy_script}"')
    for prior, name, binding in ((False, "fixed", "PRIOR"), (True, "fixedOwner", "PRIOR_OWNER")):
        old = ca._clean_launcher(owner, fixed, old_candidates, prior=prior)
        setup += assign("$" + name, ca._clean_demand_action(old_shell, old)[1])
        shell_slot = Path(r"C:\__SHELL_SLOT__")
        chrome_slot = Path(r"C:\__CHROME_SLOT__")
        template = ca._clean_launcher((owner[0], 7, "__HISTORICAL_SID__"), fixed, (chrome_slot,), prior=prior)
        setup += assign(f"$env:AI_COMMERCE_PROJECT_DEMAND_{binding}", ca._clean_demand_action(shell_slot, template)[1])
    for revision in "abcd":
        target = ca._ConfiguredDemandTarget(
            chrome, profile, "Default", "http://127.0.0.1:9444", 9444, config,
            config_pin if revision == "a" else revision * 64,
        )
        launcher = ca._clean_launcher(owner, target, (chrome,))
        setup += assign(f"$launcher{revision}", ca._clean_demand_action(Path(shell), launcher)[1])
        if revision == "a":
            previous = ca._clean_launcher(owner, target, (chrome,), previous_configured=True)
            setup += assign("$previousConfiguredAction", ca._clean_demand_action(Path(shell), previous)[1])
    harness = r"""
$ErrorActionPreference = 'Stop'
$name = 'AI-Commerce-WakeHub-9444-Clean-S-1-5-21-42'
$sid = 'S-1-5-21-42'
$env:AI_COMMERCE_TASK_CONFIGURED_SHA = $configPin
$env:AI_COMMERCE_TASK_POWERSHELL = 'C:\Current\pwsh.exe'
$env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = ''
$action = @{ Path = 'C:\Python\pythonw.exe'; WorkingDirectory = 'C:\Python'; Arguments = $launchera }
$entry = @{ Type = 0; Path = $action.Path; WorkingDirectory = $action.WorkingDirectory;
    Arguments = $fixed }
$actions = [pscustomobject]@{ Count = 1; Context = 'OwnerLabel'; Entry = $entry }
$actions | Add-Member ScriptMethod Item { param($i) $this.Entry }
$expected = @{ Settings = @{
    Enabled = $true; AllowDemandStart = $true; MultipleInstances = 2; RestartCount = 0;
    ExecutionTimeLimit = 'PT45S'; DisallowStartIfOnBatteries = $false; StopIfGoingOnBatteries = $false;
    RunOnlyIfIdle = $false; RunOnlyIfNetworkAvailable = $false
} }
$settings = $expected.Settings.Clone()
$settings.ExecutionTimeLimit = 'PT2M'
$settings.Hidden = $true
$settings.AllowHardTerminate = $false
$settings.WakeToRun = $true
$principal = @{ UserId = $sid; Id = 'OwnerLabel'; LogonType = 3; RunLevel = 0 }
$task = [pscustomobject]@{ Name = $name; Path = '\' + $name; Enabled = $true; State = 3; Instances = 0;
    LastRunTime = [datetime]::new(1899, 12, 30);
    Definition = @{ Principal = $principal; Actions = $actions; Settings = $settings; Triggers = @() } }
$task | Add-Member ScriptMethod GetInstances { param($flags) [pscustomobject]@{ Count = $this.Instances } }
$task | Add-Member ScriptProperty Xml { '<Task>' + $this.Definition.Settings.RunOnlyIfNetworkAvailable + '</Task>' }
$legacyEntry = @{ Type = 0; Path = 'C:\Removed PowerShell\7.0\pwsh.exe';
    WorkingDirectory = 'C:\Old Workdir With Unverified ACL';
    Arguments = '-NoProfile -Command "& ''C:\Missing\Google\Chrome\Application\chrome.exe'' ''--remote-debugging-port=9333'' ''--user-data-dir=C:\Old-9333''"' }
$legacyActions = [pscustomobject]@{ Count = 1; Entry = $legacyEntry }
$legacyActions | Add-Member ScriptMethod Item { param($i) $this.Entry }
$legacy = [pscustomobject]@{ Name = 'Moved-D5-CDP-AtLogon'; Enabled = $true; State = 3; Instances = 0;
    Definition = @{ Principal = $principal; Actions = $legacyActions;
        Triggers = @([pscustomobject]@{ Type = 9; Enabled = $true }) };
    Xml = '<Task><Description>stale --remote-debugging-port=9444</Description></Task>' }
$legacy | Add-Member ScriptMethod GetInstances { param($flags) [pscustomobject]@{ Count = $this.Instances } }
function Get-ReconcileRelevantTasks {
    if ($case -cne 'missing') { @{ Task = $task; Root = $true } }
    if ($case -cne 'legacy-absent') {
        @{ Task = $legacy; Root = ($case -cin @('supervisor-metadata', 'supervisor-drift')) }
    }
}
function Read-ResetJournal([bool]$completionOnly = $false) {
    if ($case -ceq 'reset-malformed') { throw 'RESET_UNVERIFIED' }
    $reset
}
$reset = @{ State = 'RESET_COMPLETE'; Backup = 'completed reset with a different task image' }
$state = [pscustomobject]@{ SubKeyCount = 0; Entries = @{} }
$state | Add-Member ScriptMethod GetValueNames { @($this.Entries.Keys) }
$state | Add-Member ScriptMethod GetValueKind {
    param($field)
    if ($field -ceq 'DemandMigrationComplete' -or ($field -ceq 'LaunchPending' -and
        $this.Entries[$field] -is [int])) { [Microsoft.Win32.RegistryValueKind]::DWord }
    else { [Microsoft.Win32.RegistryValueKind]::String }
}
$state | Add-Member ScriptMethod GetValue { param($field) $this.Entries[$field] }
$state | Add-Member ScriptMethod Dispose {}
$fixtureMigrationKey = $state # The read script has its own $state in the calling scope.
function Open-MigrationState($write) {
    if ($write -and $case -cnotin @('repeat-upgrades', 'deployed-upgrades')) { throw 'UNEXPECTED_WRITE' }
    if ($write -and $script:failure -ceq 'competing-completion') {
        $fixtureMigrationKey.Entries.ProjectDemandRebindComplete = '0' * 64
    }
    $fixtureMigrationKey
}
function Read-Registration {
    if ($case -ceq 'native-precheck-exception' -and $env:AI_COMMERCE_TASK_START_SESSION) { throw 'PRIVATE' }
    switch ($readDrift) {
        'time' { $task.LastRunTime = $task.LastRunTime.AddTicks(1) }
        'result' { $task.LastTaskResult = 0 }
        'definition' { $task.Definition.Triggers = @(9) }
        'pin' { $entry.Arguments += ' ' }
        'instances' { $task.InstanceCollection = $readbackInstances }
    }
    $task
}
function Test-DemandRuntime { $case -cne 'runtime-unavailable' }
function Test-ProjectRebindRuntime { $case -cne 'rebind-runtime-missing' }
function Test-TrustedPowerShell($image) {
    if ($image -cne $env:AI_COMMERCE_TASK_POWERSHELL) { throw 'historical shell was queried' }
    $true
}
function Test-SignedExecutable { throw 'historical executable was queried' }
function Test-PathCustody { throw 'historical ACL was queried' }
switch ($case) {
    'historic-owner' { $entry.Arguments = $fixedOwner }
    'metadata' { $task.Enabled = $false; $task.State = 1; $settings.Enabled = $false }
    'case-only' { $entry.Path = $action.Path.ToUpperInvariant(); $entry.WorkingDirectory += '\' }
    'current' { $entry.Arguments = $action.Arguments }
    { $_ -cin @('previous-configured', 'unknown-configured') } {
        $env:AI_COMMERCE_PROJECT_DEMAND_PREVIOUS_CONFIGURED = $previousConfiguredAction
        $env:AI_COMMERCE_PROJECT_DEMAND_REQUIRE_PREVIOUS = '1'
        $entry.Arguments = if ($_ -ceq 'previous-configured') { $previousConfiguredAction }
                           else { $previousConfiguredAction + ' ' }
    }
    'current-blocked' { $entry.Arguments = $action.Arguments; $settings.RunOnlyIfNetworkAvailable = $true }
    'current-old-gui' {
        $entry.Path = 'C:\Removed Python\pythonw.exe'; $entry.WorkingDirectory = 'C:\Removed Python'
        $entry.Arguments = $action.Arguments
    }
    'wrong-action' { $entry.Arguments += '; arbitrary code' }
    'wrong-workdir' { $entry.WorkingDirectory = 'C:\Other' }
    'wrong-profile' { $entry.Arguments = $fixed.Replace('WakeHub-9444-Clean', 'Other') }
    'wrong-port' { $entry.Arguments = $fixed.Replace('--remote-debugging-port=9444', '--remote-debugging-port=9333') }
    'wrong-task-path' { $task.Path = '\other\' + $name }
    'multiple-actions' { $actions.Count = 2 }
    'instance' { $task.Instances = 1 }
    'queued' { $task.State = 2 }
    'trigger' { $task.Definition.Triggers = @(9) }
    'owner' { $principal.UserId = 'S-1-5-18' }
    { $_ -cin @('opaque-legacy', 'opaque-legacy-idle', 'opaque-legacy-disabled') } {
        $legacyEntry.Arguments = '-NoProfile -EncodedCommand eAB4AA=='
        if ($_ -ceq 'opaque-legacy') { $legacy.State = 4; $legacy.Instances = 1 }
        if ($_ -ceq 'opaque-legacy-disabled') { $legacy.State = 1; $legacy.Enabled = $false }
        $entry.Arguments = $action.Arguments
    }
    { $_ -cin @('opaque-chrome-route', 'opaque-chrome-route-active', 'opaque-chrome-route-queued',
        'opaque-chrome-route-unverifiable') } {
        $legacy.Name = 'Other-Task'
        $legacyEntry.Arguments = '-NoProfile -Command "& ''C:\Missing\Google\Chrome\Application\chrome.exe'' $env:D5_CDP_SWITCH"'
        if ($_ -ceq 'opaque-chrome-route-active') { $legacy.State = 4; $legacy.Instances = 1 }
        if ($_ -ceq 'opaque-chrome-route-queued') { $legacy.State = 2 }
        if ($_ -ceq 'opaque-chrome-route-unverifiable') { $legacy.Instances = 'unverified' }
    }
    'competing-task' {
        $legacy.Name = 'Other-Task'; $legacyEntry.Path = 'C:\Missing\chrome.exe'
        $legacyEntry.Arguments = '"/ReMoTe-DeBuGgInG-PoRt" "9444"'
    }
    'selected-profile' { $legacyEntry.Arguments = $legacyEntry.Arguments.Replace('C:\Old-9333', $env:AI_COMMERCE_TASK_CONFIGURED_PROFILE) }
    'independent-running' { $legacy.State = 4; $legacy.Instances = 1; $entry.Arguments = $action.Arguments }
    'independent-chrome' {
        $legacy.State = 4; $legacy.Instances = 1; $legacyEntry.Path = 'C:\Moved\chrome.exe'
        $legacyEntry.Arguments = '--remote-debugging-port=9333 --user-data-dir=C:\Other'
        $entry.Arguments = $action.Arguments
    }
    'disabled-claim' {
        $legacy.Enabled = $false; $legacy.State = 1
        $legacyEntry.Arguments = '--remote-debugging-port=9444'; $entry.Arguments = $action.Arguments
    }
    'disabled-running-claim' {
        $legacy.Enabled = $false; $legacyEntry.Arguments = '--remote-debugging-port=9444'; $legacy.Instances = 1
    }
    'unrelated-metadata' {
        $legacy.Name = 'AI-Commerce-WakeHub-Other'; $legacyEntry.Path = 'C:\Windows\defrag.exe'
        $legacyEntry.Arguments = ''; $entry.Arguments = $action.Arguments
    }
    'unrelated-shell' {
        $legacy.Name = 'Owner-Maintenance'
        $legacyEntry.Arguments = '-NoProfile -File "C:\Owner\AI-Commerce\Maintenance\Clear-Cache.ps1"'
        $entry.Arguments = $action.Arguments
    }
    'supervisor-drift' {
        $legacy.Name = 'AI-Commerce-WakeHub-Supervisor'; $legacyEntry.Path = 'C:\Current\pythonw.exe'
        $legacyEntry.Arguments = 'unproven Supervisor bootstrap'
    }
    'supervisor-metadata' {
        $legacy.Name = 'AI-Commerce-WakeHub-Supervisor'; $legacyEntry.Path = 'C:\Current\pythonw.exe'
        $legacyEntry.WorkingDirectory = 'C:\Checkout'; $legacyEntry.Arguments = 'exact Supervisor bootstrap'
        $env:AI_COMMERCE_9444_SUPERVISOR_IMAGE = $legacyEntry.Path
        $env:AI_COMMERCE_9444_SUPERVISOR_ROOT = $legacyEntry.WorkingDirectory
        $env:AI_COMMERCE_9444_SUPERVISOR_ARGUMENTS = $legacyEntry.Arguments
        $entry.Arguments = $action.Arguments
    }
    'legacy-absent' { $entry.Arguments = $action.Arguments }
    'runtime-unavailable' { $entry.Arguments = $action.Arguments }
    { $_ -cin @('file-independent', 'file-conflict') } {
        $legacyEntry.Arguments = $legacyFileArguments; $entry.Arguments = $action.Arguments
    }
    'inactive-legacy-file' {
        $legacy.Definition.Triggers = @()
        $legacyEntry.Arguments = $legacyFileArguments; $entry.Arguments = $action.Arguments
    }
    'config-drift' { $env:AI_COMMERCE_TASK_CONFIGURED_SHA = '9' * 64 }
    'launch-pending' { $state.Entries.LaunchPending = 1 }
    'install-pending' { $state.Entries.AutostartPending = 1 }
    'reset-incomplete' { $reset.State = 'RESET_INCOMPLETE' }
    'migration-incomplete' { $state.Entries.DemandMigrationRollback = 'possible migration' }
    'completed-migration-metadata' {
        $state.Entries.DemandMigrationRollback = ''
        $state.Entries.DemandMigrationComplete = 1
        $entry.Arguments = $action.Arguments
    }
    { $_ -cin @('native-precheck-exception', 'native-runex-exception', 'historical-result') } {
        $entry.Arguments = $action.Arguments
    }
    'malformed-rebind' {
        $state.Entries.ProjectDemandRebind = '{"oldAction":"duplicate","oldAction":"duplicate"}'
        $state.Entries.ProjectDemandRebindComplete = Get-RebindHash $state.Entries.ProjectDemandRebind
        break
    }
    { $_ -clike '*-rebind' -or $_ -ceq 'completed-current' -or $_ -ceq 'rebind-incomplete' } {
        $priorAction = if ($_ -ceq 'completed-current') { $action.Arguments } else { 'prior configured launcher' }
        $state.Entries.ProjectDemandRebind = ConvertTo-Json -Compress -InputObject ([ordered]@{
            oldAction = Get-RebindHash $entry.Arguments; enabled = $true;
            target = 'b' * 64; newAction = Get-RebindHash $priorAction
        })
        $entry.Arguments = $priorAction
        if ($_ -cne 'rebind-incomplete') {
            $state.Entries.ProjectDemandRebindComplete = Get-RebindHash $state.Entries.ProjectDemandRebind
        }
        if ($_ -ceq 'corrupt-rebind') { $state.Entries.ProjectDemandRebindComplete = '0' * 64 }
    }
}
$registered = if ($case -cne 'missing') { $task }
"""
    isolation_cases = {
        "instance": "CHROME_DEMAND_TASK_BUSY",
        "opaque-legacy-idle": None,
        "opaque-legacy": "PROJECT_DEMAND_CLAIM_UNRESOLVED",
        "opaque-chrome-route": None,
        "opaque-chrome-route-active": "PROJECT_DEMAND_CLAIM_UNRESOLVED",
        "opaque-chrome-route-queued": "PROJECT_DEMAND_CLAIM_UNRESOLVED",
        "opaque-chrome-route-unverifiable": "PROJECT_DEMAND_CLAIM_UNRESOLVED",
        "competing-task": "PROJECT_DEMAND_TASK_CONFLICT",
        "selected-profile": "PROJECT_DEMAND_TASK_CONFLICT",
        "file-conflict": "PROJECT_DEMAND_TASK_CONFLICT",
        "disabled-running-claim": "PROJECT_DEMAND_TASK_CONFLICT",
        "supervisor-drift": "PROJECT_DEMAND_CLAIM_UNRESOLVED",
        "file-independent": None,
        "independent-running": None,
        "independent-chrome": None,
        "opaque-legacy-disabled": None,
        "runtime-unavailable": "AUTOSTART_RUNTIME_UNAVAILABLE",
        "migration-incomplete": "UNKNOWN_EFFECT",
        "completed-migration-metadata": None,
        "native-precheck-exception": None,
        "native-runex-exception": None,
        "historical-result": None,
    }
    if change in ("repeat-upgrades", "deployed-upgrades"):
        probe = r"""
function Test-ProjectDemandConfig { $true } # Subsequent synthetic revisions use fixture action pins.
$script:writes = 0
$script:registrations = 0
$script:failure = ''
$state | Add-Member ScriptMethod SetValue {
    param($field, $value, $kind)
    if ($script:failure -ceq 'before-reservation' -and $field -ceq 'ProjectDemandRebind') { throw 'crash' }
    if ($script:failure -ceq 'before-completion' -and $field -ceq 'ProjectDemandRebindComplete') { throw 'crash' }
    $this.Entries[$field] = $value
    $script:writes++
}
$state | Add-Member ScriptMethod Flush {
    if (($script:failure -ceq 'after-reservation' -and $script:writes -eq 1) -or
        ($script:failure -ceq 'after-completion' -and $script:writes -eq 2)) { throw 'crash' }
}
$folder = [pscustomobject]@{}
$folder | Add-Member ScriptMethod RegisterTaskDefinition {
    param($taskName, $definition, $flags, $user, $password, $logon, $sddl)
    if ((Get-ProjectRebindState $state) -cne 'UNRESOLVED' -or $taskName -cne $name -or
        $flags -ne 52 -or $logon -ne 3 -or $user -or $password -or $sddl) { throw 'unfenced registration' }
    $script:registrations++
    if ($script:failure -ceq 'bad-readback') { $entry.Arguments = 'unexpected launcher' }
    if ($script:failure -ceq 'settings-readback-drift') { $settings.ExecutionTimeLimit = 'PT2M' }
    if ($script:failure -ceq 'last-run-drift') { $task.LastRunTime = $task.LastRunTime.AddSeconds(1) }
    if ($script:failure -cne 'ambiguous-reply') { $task }
}
$fixedAction = $entry.Arguments
$entry.Arguments = $launcherb
$deployed = $case -ceq 'deployed-upgrades'
if ($deployed) {
    # The deployed writer packed Get-ResetSnapshot's task XML string and the
    # evidence from Get-RebindHistory, Get-RebindD5 and Get-RebindHistoricalJournal.
    $image = '<?xml version="1.0" encoding="UTF-16"?>' + "`r`n" +
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">' +
        "<RegistrationInfo><URI>\$name</URI></RegistrationInfo><Triggers/>" +
        "<Actions><Exec><Command>$($entry.Path)</Command><Arguments>$([Security.SecurityElement]::Escape($fixedAction))</Arguments>" +
        "<WorkingDirectory>$($entry.WorkingDirectory)</WorkingDirectory></Exec></Actions></Task>"
    $history = [ordered]@{ last = [datetime]::new(1899, 12, 30).Ticks; never = $true }
    $historicJournal = ConvertTo-Json -Compress -InputObject @($null, $null, 'RESET_COMPLETE', 'past reset image')
    $singleton = ConvertTo-Json -Compress -InputObject ([ordered]@{
        task = $image; history = $history; pending = $true; d5 = Get-RebindHash 'past D5 evidence'
        journal = Get-RebindHash $historicJournal; target = 'b' * 64; newAction = Get-RebindHash $launcherb
    })
} else {
    $singleton = ConvertTo-Json -InputObject ([ordered]@{
        oldAction = Get-RebindHash $fixedAction; enabled = $true; target = 'b' * 64
        newAction = Get-RebindHash $launcherb
    })
}
$singletonHash = Get-RebindHash $singleton
if ($deployed) {
    $env:AI_COMMERCE_TASK_CONFIGURED_SHA = 'b' * 64
    $action.Arguments = $launcherb
    $state.Entries.ProjectDemandRebind = $singleton
    $state.Entries.ProjectDemandRebindComplete = $singletonHash
    $journal = Get-ProjectRebindJournal $state
    if ($journal.State -cne 'COMPLETE' -or $journal.Record -cne $singleton -or
        $journal.Completion -cne $singletonHash -or !(Test-Registration $task) -or
        !(Test-Ready $task) -or !(Test-ProjectDemandJournal $state) -or (Get-ProjectDemandIsolationFailure) -or
        (Invoke-FixtureRebind) -cne 'PROJECT_DEMAND_TASK_ALREADY_READY' -or $script:writes -or $script:registrations) {
        throw 'deployed current action did not stay ready without writes'
    }
    $invalid = [ordered]@{
        'malformed' = $singleton.Substring(0, $singleton.Length - 1)
        'duplicate' = $singleton.Replace('"pending":true', '"pending":true,"pending":true')
        'nested-duplicate' = $singleton.Replace('"never":true', '"never":true,"never":true')
        'unknown-field' = $singleton.Replace('{"task":', '{"extra":null,"task":')
        'wrong-type' = $singleton.Replace('"never":true', '"never":"true"')
        'wrong-task-shape' = $singleton.Replace('Task version=', 'Other version=').Replace('</Task>', '</Other>')
        'wrong-action' = $singleton.Replace((Get-RebindHash $launcherb), (Get-RebindHash $launcherc))
        'torn' = $singleton + $rebindSeparator
        'non-initial-singleton' = $singleton + $rebindSeparator + $singleton
        'bad-hash' = $singleton
        'missing-completion' = $singleton
    }
    foreach ($invalidCase in $invalid.GetEnumerator()) {
        $record = $invalidCase.Value
        $state.Entries.ProjectDemandRebind = $record
        $state.Entries.ProjectDemandRebindComplete = Get-RebindHash $record
        if ($invalidCase.Key -ceq 'bad-hash') { $state.Entries.ProjectDemandRebindComplete = '0' * 64 }
        if ($invalidCase.Key -ceq 'missing-completion') { $state.Entries.Remove('ProjectDemandRebindComplete') }
        if ((Get-ProjectRebindState $state) -cne 'UNRESOLVED' -or
            (Invoke-FixtureRebind) -cne 'UNKNOWN_EFFECT' -or $script:writes -or $script:registrations) {
            throw "unsafe deployed record: $($invalidCase.Key)"
        }
    }
}
$env:AI_COMMERCE_TASK_CONFIGURED_SHA = 'c' * 64
$action.Arguments = $launcherc
foreach ($failure in @('wrong-target', 'journal-full', 'before-reservation', 'competing-completion',
    'after-reservation', 'before-completion', 'bad-readback', 'settings-readback-drift',
    'last-run-drift', 'ambiguous-reply', 'after-completion', '')) {
    $script:writes = $script:registrations = 0
    $script:failure = $failure
    $entry.Arguments = $launcherb
    if ($failure -ceq 'settings-readback-drift') { $settings.RunOnlyIfNetworkAvailable = $true }
    $record = switch ($failure) {
        'wrong-target' { $singleton.Replace(('b' * 64), ('d' * 64)) }
        'journal-full' { $singleton.PadRight(140000) }
        default { $singleton }
    }
    $state.Entries.ProjectDemandRebind = $record
    $state.Entries.ProjectDemandRebindComplete = Get-RebindHash $record
    $env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = ''
    $pin = Invoke-FixtureRebind
    if ($failure -cin @('wrong-target', 'journal-full')) {
        $expectedPin = if ($deployed -and $failure -ceq 'wrong-target') { 'UNKNOWN_EFFECT' }
            elseif ($failure -ceq 'wrong-target') { 'PROJECT_DEMAND_ACTION_UNPROVEN' }
            else { 'PROJECT_DEMAND_TASK_UNPROVEN' }
        if ($pin -cne $expectedPin -or $script:writes) { throw "unsafe probe: $failure" }
        continue
    }
    if ($pin -cnotmatch '\A[A-F0-9]{64}\z') { throw "unproven upgrade: $failure" }
    $env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = $pin
    $result = Invoke-FixtureRebind
    if ($failure -and $result -cne 'UNKNOWN_EFFECT') { throw "unfenced failure: $failure" }
    if (!$failure -and $result -cne 'PROJECT_DEMAND_TASK_REBOUND') { throw 'second upgrade failed' }
    $expectedCounts = switch ($failure) {
        { $_ -cin @('before-reservation', 'competing-completion') } { 0; 0; break }
        'after-reservation' { 1; 0 }
        { $_ -cin @('before-completion', 'bad-readback', 'settings-readback-drift', 'last-run-drift', 'ambiguous-reply') } { 1; 1; break }
        default { 2; 1 }
    }
    if ($script:writes -ne $expectedCounts[0] -or $script:registrations -ne $expectedCounts[1]) {
        throw "unexpected effects: $failure"
    }
    $journal = Get-ProjectRebindJournal $state
    if ($failure -cin @('', 'before-reservation', 'after-completion')) {
        if ($journal.State -cne 'COMPLETE') { throw "lost completion: $failure" }
    } else {
        $env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = ''
        if ($journal.State -cne 'UNRESOLVED' -or (Invoke-FixtureRebind) -cne 'UNKNOWN_EFFECT') {
            throw "torn journal accepted: $failure"
        }
    }
    if ($script:writes -and !$state.Entries.ProjectDemandRebind.StartsWith(($singleton + $rebindSeparator))) {
        throw 'lost singleton bytes'
    }
}
$second = Get-ProjectRebindJournal $state
if ($second.Attempt.previous -cne $singletonHash -or $second.Attempt.target -cne ('c' * 64)) {
    throw 'lost singleton completion'
}
if (!(Test-Registration $task) -or !(Test-ProjectDemandJournal $state)) { throw 'current action not ready' }
$env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = ''
if ((Invoke-FixtureRebind) -cne 'PROJECT_DEMAND_TASK_ALREADY_READY' -or $script:writes -ne 2) {
    throw 'current action was reserved again'
}
$env:AI_COMMERCE_TASK_CONFIGURED_SHA = 'd' * 64
$action.Arguments = $launcherd
$entry.Arguments = $launcherb
if ((Invoke-FixtureRebind) -cne 'PROJECT_DEMAND_ACTION_UNPROVEN') { throw 'stale action accepted' }
$entry.Arguments = $launcherc
$env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = Invoke-FixtureRebind
if ((Invoke-FixtureRebind) -cne 'PROJECT_DEMAND_TASK_REBOUND') { throw 'third upgrade failed' }
$third = Get-ProjectRebindJournal $state
if ($third.State -cne 'COMPLETE' -or $third.Attempt.previous -cne $second.Completion -or
    !$third.Record.StartsWith(($second.Record + $rebindSeparator)) -or $script:writes -ne 4 -or
    $script:registrations -ne 2 -or !(Test-Registration $task)) { throw 'third upgrade lost proof' }

# Exercise the same transaction with a fresh synthetic registry and a fixed task.
$state.Entries = @{}
$entry.Arguments = $fixedAction
$entry.Path = 'C:\Removed Python\pythonw.exe'
$entry.WorkingDirectory = 'C:\Removed Python'
$env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = ''
$env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = Invoke-FixtureRebind
if ((Invoke-FixtureRebind) -cne 'PROJECT_DEMAND_TASK_REBOUND') { throw 'first upgrade failed' }
$first = Get-ProjectRebindJournal $state
if ($first.State -cne 'COMPLETE' -or $first.Attempt.previous -cne '' -or $script:writes -ne 6 -or
    $script:registrations -ne 3 -or !(Test-Registration $task)) { throw 'first upgrade lost proof' }

# A trusted GUI runtime upgrade can change only the executable and workdir.
$action.Path = 'C:\NewPython\pythonw.exe'
$action.WorkingDirectory = 'C:\NewPython'
$env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = ''
$env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = Invoke-FixtureRebind
if ((Invoke-FixtureRebind) -cne 'PROJECT_DEMAND_TASK_REBOUND') { throw 'GUI upgrade failed' }
$gui = Get-ProjectRebindJournal $state
if ($gui.State -cne 'COMPLETE' -or $gui.Attempt.previous -cne $first.Completion -or
    !$gui.Record.StartsWith(($first.Record + $rebindSeparator)) -or $gui.Attempt.newPath -cne $action.Path -or
    $script:writes -ne 8 -or $script:registrations -ne 4 -or !(Test-Registration $task)) { throw 'GUI upgrade lost proof' }

foreach ($settingsOnly in @('appended', 'fresh')) {
    if ($settingsOnly -ceq 'fresh') { $state.Entries = @{} }
    $history = Get-ProjectRebindJournal $state
    $script:writes = $script:registrations = 0
    $settings.RunOnlyIfNetworkAvailable = $true
    $env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = ''
    $env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = Invoke-FixtureRebind
    $settings.RunOnlyIfNetworkAvailable = $false
    $settings.AllowDemandStart = $false
    if ((Invoke-FixtureRebind) -cne 'PROJECT_DEMAND_SNAPSHOT_DRIFT' -or $script:writes -or $script:registrations) {
        throw 'settings changed between probe and write'
    }
    $env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = ''
    $env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = Invoke-FixtureRebind
    $result = Invoke-FixtureRebind
    if ($result -cne 'PROJECT_DEMAND_TASK_REBOUND') { throw "settings-only upgrade ($settingsOnly) failed: $result" }
    $done = Get-ProjectRebindJournal $state
    $env:AI_COMMERCE_PROJECT_DEMAND_SNAPSHOT = ''
    if ($done.State -cne 'COMPLETE' -or $done.Attempt.oldAction -cne $done.Attempt.newAction -or
        $done.Attempt.previous -cne [string]$history.Completion -or
        ($history.Record -and !$done.Record.StartsWith(($history.Record + $rebindSeparator))) -or
        (Invoke-FixtureRebind) -cne 'PROJECT_DEMAND_TASK_ALREADY_READY' -or
        $script:writes -ne 2 -or $script:registrations -ne 1) { throw 'settings-only upgrade lost proof' }
}
'VERIFIED'
"""
    elif change in isolation_cases:
        assert ca._CLEAN_9444_PROJECT_TASK_START.count(".RunEx(") == 1
        start = ca._CLEAN_9444_PROJECT_TASK_START.replace(ca._CLEAN_9444_PROJECT_TASK, "", 1)
        start = re.sub(r"\bexit\b", "return", start)
        probe = "function Invoke-FixtureStart {\n" + start + "}\n" + r"""
$legacyBefore = ConvertTo-Json -InputObject $legacy -Depth 8 -Compress
$script:runCalls = 0
$task | Add-Member ScriptMethod RunEx {
    $script:runCalls++
    if ($case -ceq 'native-runex-exception') { throw 'PRIVATE' }
    [pscustomobject]@{ InstanceGuid = 'synthetic-instance' }
}
$actionBefore = $entry.Arguments
$rebind = Invoke-FixtureRebind
if ($entry.Arguments -cne $actionBefore) { throw 'Rebind probe changed the registered action' }
$entry.Arguments = $action.Arguments
$read = Invoke-FixtureRead
if ($case -ceq 'historical-result') {
    $task.LastRunTime = [datetime]::UtcNow
    $task | Add-Member NoteProperty LastTaskResult 0
    $ticks = $task.LastRunTime.ToFileTimeUtc()
    $env:AI_COMMERCE_TASK_PROJECT_START_WINDOW = "$($ticks - 1):$($ticks + 1)"
    if ((Invoke-FixtureRead) -cne 'ALREADY_ENROLLED') { throw 'Exact task history should corroborate' }
    $task.LastTaskResult = 1
    if ((Invoke-FixtureRead) -cne 'PROJECT_DEMAND_SNAPSHOT_DRIFT') { throw 'Failed result was accepted' }
    $task.LastTaskResult = 0
    $env:AI_COMMERCE_TASK_PROJECT_START_WINDOW = "$($ticks + 1):$($ticks + 2)"
    if ((Invoke-FixtureRead) -cne 'PROJECT_DEMAND_SNAPSHOT_DRIFT') { throw 'Out-of-window run was accepted' }
    Remove-Item Env:AI_COMMERCE_TASK_PROJECT_START_WINDOW
    # Model a method returning an enumerable object without emitting its items.
    $emptyInstances = [Collections.Generic.List[object]]::new()
    $activeInstances = [Collections.Generic.List[object]]::new()
    $activeInstances.Add([pscustomobject]@{ InstanceGuid = 'synthetic-instance' })
    $task | Add-Member NoteProperty InstanceCollection $emptyInstances
    $task | Add-Member -Force ScriptMethod GetInstances { param($flags) return ,$this.InstanceCollection }
    $direct = $task.GetInstances(0)
    $conditional = if ($task) { $task.GetInstances(0) }
    if (![object]::ReferenceEquals($direct, $emptyInstances) -or $direct.Count -isnot [int] -or
        $direct.Count -ne 0 -or $null -ne $conditional) { throw 'Fixture lost collection enumeration semantics' }

    $env:AI_COMMERCE_TASK_PROJECT_LAUNCHER_RESULT_ONLY = '1'
    $env:AI_COMMERCE_TASK_PROJECT_SETUP_AFTER = [string]($ticks - 1)
    $task.LastTaskResult = 44175
    $ordinary = Invoke-FixtureRead
    if ($ordinary -cne 'READY HIST_EXIT_OTHER PROJECT_LAUNCHER_UNKNOWN_EFFECT') {
        throw "Ordinary history lost the launcher result: $ordinary"
    }
    $task.LastTaskResult = 44164
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER PROFILE_LOCKED') { throw 'Missing launcher code' }
    $task.LastTaskResult = 49999
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER UNKNOWN') { throw 'Unknown code leaked' }
    $task.LastTaskResult = 44164
    $env:AI_COMMERCE_TASK_PROJECT_SETUP_AFTER = [string]$ticks
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER UNKNOWN') { throw 'Stale result was attributed' }
    $env:AI_COMMERCE_TASK_PROJECT_OWNED_RECONCILE = '1'
    $env:AI_COMMERCE_TASK_PROJECT_SETUP_AFTER = [string]($ticks - 1)
    $state.Entries.LaunchPending = 1
    $task.LastTaskResult = 44175
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER PROJECT_LAUNCHER_UNKNOWN_EFFECT' -or
        $state.Entries.LaunchPending -cne 1) { throw 'Owned history did not preserve pending' }
    $task.LastTaskResult = 0
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_0 SUCCESS') { throw 'Owned history lost exit-zero proof' }
    $task.LastTaskResult = 44164
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER UNKNOWN') { throw 'Pre-spawn failure was accepted' }
    $task.LastTaskResult = 49999
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER UNKNOWN') { throw 'Unrecognized owned result was accepted' }
    $task.LastTaskResult = 44175
    foreach ($staleStart in @($ticks, ($ticks - [TimeSpan]::FromSeconds(40).Ticks - 1))) {
        $env:AI_COMMERCE_TASK_PROJECT_SETUP_AFTER = [string]$staleStart
        if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER UNKNOWN') { throw 'Owned history outside reservation' }
    }
    $env:AI_COMMERCE_TASK_PROJECT_SETUP_AFTER = [string]($ticks - 1)
    $state.Entries.LaunchPending = '1'
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER UNKNOWN') { throw 'Invalid pending type accepted' }
    $state.Entries.LaunchPending = 1
    $state.Entries.AutostartPending = 1
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER UNKNOWN') { throw 'Autostart conflict accepted' }
    $state.Entries.Remove('AutostartPending')
    $state.Entries.ProjectDemandRebind = 'unresolved'
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER UNKNOWN') { throw 'Unresolved journal accepted' }
    $state.Entries.Remove('ProjectDemandRebind')
    $task.LastRunTime = [datetime]::UtcNow.AddSeconds(10)
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER UNKNOWN') { throw 'Future history accepted' }
    $task.LastRunTime = [datetime]::FromFileTimeUtc($ticks)
    $task.InstanceCollection = $activeInstances
    if ((Invoke-FixtureRead) -cne 'ACTIVE HIST_EXIT_OTHER UNKNOWN') { throw 'Active task accepted' }
    $task.InstanceCollection = $emptyInstances

    function Invoke-FixtureDriftingRead($readDrift, $readbackInstances) {
        try { Invoke-FixtureRead }
        finally {
            $task.LastRunTime = [datetime]::FromFileTimeUtc($ticks)
            $task.LastTaskResult = 44175
            $task.Definition.Triggers = @()
            $entry.Arguments = $action.Arguments
            $task.InstanceCollection = $emptyInstances
        }
    }
    foreach ($drift in @('time', 'result', 'definition', 'pin')) {
        if ((Invoke-FixtureDriftingRead $drift) -cne 'UNKNOWN HIST_EXIT_OTHER UNKNOWN') {
            throw "Changed $drift accepted at readback"
        }
    }
    if ((Invoke-FixtureDriftingRead 'instances' $activeInstances) -cne 'UNKNOWN HIST_EXIT_OTHER UNKNOWN') {
        throw 'Active task accepted at readback'
    }
    foreach ($unproven in @($null, [pscustomobject]@{ Count = $null }, [pscustomobject]@{ Count = '0' })) {
        $task.InstanceCollection = $unproven
        if ((Invoke-FixtureRead) -cne 'UNKNOWN HIST_EXIT_OTHER UNKNOWN') { throw 'Unproven initial count accepted' }
        $task.InstanceCollection = $emptyInstances
        if ((Invoke-FixtureDriftingRead 'instances' $unproven) -cne 'UNKNOWN HIST_EXIT_OTHER UNKNOWN') {
            throw 'Unproven readback count accepted'
        }
    }
    $entry.Arguments += ' '
    if ((Invoke-FixtureRead) -cne 'UNKNOWN HIST_UNAVAILABLE UNKNOWN') { throw 'Changed action accepted' }
    $entry.Arguments = $action.Arguments
    $state.Entries.Remove('LaunchPending')
    if ((Invoke-FixtureRead) -cne 'READY HIST_EXIT_OTHER PROJECT_LAUNCHER_UNKNOWN_EFFECT') {
        throw 'Interrupted marker cleanup lost the correlated result'
    }
    Remove-Item Env:AI_COMMERCE_TASK_PROJECT_OWNED_RECONCILE
    Remove-Item Env:AI_COMMERCE_TASK_PROJECT_SETUP_AFTER, Env:AI_COMMERCE_TASK_PROJECT_LAUNCHER_RESULT_ONLY
}
if ($script:runCalls) { throw 'Read or Rebind invoked RunEx' }
$env:AI_COMMERCE_TASK_START_SESSION = [string][Diagnostics.Process]::GetCurrentProcess().SessionId
$start = Invoke-FixtureStart
if ((ConvertTo-Json -InputObject $legacy -Depth 8 -Compress) -cne $legacyBefore) {
    throw 'Legacy task changed'
}
@{ rebind = $rebind; read = $read; start = $start; runs = $script:runCalls } | ConvertTo-Json -Compress
"""
    elif change == "inactive-legacy-file":
        probe = r"""
$script:legacyReads = 0
function Get-Item($LiteralPath, [switch]$Force) {
    if ($LiteralPath -ceq $legacyFile) { $script:legacyReads++ }
    Microsoft.PowerShell.Management\Get-Item @PSBoundParameters
}
Invoke-FixtureRebind
if ($script:legacyReads) { throw 'Rebind inspected an idle unrelated task script' }
"""
    else:
        probe = "Invoke-FixtureRebind\n"
    # Synthetic multi-upgrade fixtures repeat native script branches and need
    # a larger subprocess budget. Ordinary cases retain 20 seconds.
    process_timeout = 60 if change in ("repeat-upgrades", "deployed-upgrades") else 20
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command",
         "& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))"],
        input=f"$case = '{change}'\n" + logic + setup + harness
        + "function Invoke-FixtureRead {\n" + read + "}\n"
        + "function Invoke-FixtureRebind {\n" + transaction + "}\n" + probe,
        text=True, capture_output=True, timeout=process_timeout,
    )
    assert result.returncode == 0, result.stderr
    diagnostics = [line.split() for line in result.stderr.splitlines()]
    assert all(len(parts) == 3 and parts[0] == "PROJECT_REBIND"
               and parts[1] in ca._PROJECT_REBIND_NATIVE_STAGES
               and parts[2] in ca._PROJECT_REBIND_NATIVE_HOLDS | {"NATIVE_EXCEPTION"}
               for parts in diagnostics), result.stderr
    code = result.stdout.strip()
    if change in isolation_cases:
        hold = isolation_cases[change]
        isolation = json.loads(code)
        code = isolation.pop("rebind")
        native_start = {
            "migration-incomplete": "PROJECT_START_JOURNAL_UNRESOLVED",
            "native-precheck-exception": "PROJECT_DEMAND_DEFINITION_UNPROVEN",
            "native-runex-exception": "UNKNOWN_EFFECT",
        }.get(change, hold or "START_REQUESTED")
        assert isolation == {
            "read": hold or "ALREADY_ENROLLED",
            "start": native_start,
            "runs": int(native_start == "START_REQUESTED" or change == "native-runex-exception"),
        }
    if expected == "REBIND":
        assert len(code) == 64 and all(char in "0123456789ABCDEF" for char in code)
    elif expected == "READY":
        assert code == "PROJECT_DEMAND_TASK_ALREADY_READY"
    else:
        assert code == expected
    if expected in ca._PROJECT_REBIND_NATIVE_HOLDS:
        assert len(diagnostics) == 1 and diagnostics[0][2] == expected
    register = native.index(".RegisterTaskDefinition($name, $definition, 52,")
    assert native.count(".RegisterTaskDefinition(") == 1
    assert native.index("$key.SetValue('ProjectDemandRebind',") < register
    assert register < native.index("$key.SetValue('ProjectDemandRebindComplete',")
    assert all(forbidden not in native for forbidden in (".DeleteTask(", ".DeleteValue(", ".RunEx("))


def test_clean_9444_reconcile_read_is_strictly_readonly_and_sanitized(clean_9444, monkeypatch):
    for forbidden in (
        ".RegisterTaskDefinition(", ".RunEx(", ".CreateSubKey(",
        ".SetValue(", ".DeleteValue(", ".DeleteTask(", "Open-MigrationState $true",
    ):
        assert forbidden not in ca._CLEAN_9444_FORENSIC_READ_SCRIPT
    journal_reader = ca._CLEAN_9444_FORENSIC_READ_SCRIPT.split("function Get-ReconcileJournalState", 1)[1]
    journal_reader = journal_reader.split("function Get-ReconcileRelevantTasks", 1)[0]
    assert "Open-MigrationState $false" in journal_reader
    for forbidden in ("Get-Content", "ReadAll", "OpenRead", "Get-ChildItem"):
        assert forbidden not in journal_reader

    owner = clean_9444
    local = owner[0]
    target, candidates = ca._clean_target(owner)
    pwsh_7 = local / "PowerShell" / "7" / "pwsh.exe"
    pwsh_77 = local / "PowerShell" / "7.7" / "pwsh.exe"
    historical = local / "Windows" / "System32" / "WindowsPowerShell" / "v1.0"
    monkeypatch.setattr(ca, "_trusted_powershells", lambda: (pwsh_7, pwsh_77))
    # Simulate absent/conflicting task where _powershell() fails task image resolution;
    # the read-only reconciler must still run using trusted[0] and full trusted specs.
    monkeypatch.setattr(
        ca, "_powershell",
        lambda: (_ for _ in ()).throw(ca.AcquisitionBlocked("POWERSHELL_UNAVAILABLE")),
    )
    monkeypatch.setattr(ca, "_historical_legacy_workdir", lambda: historical)
    monkeypatch.setitem(ca.os.environ, "AI_COMMERCE_TASK_REGISTRY", "PRIVATE_UNTRUSTED_REGISTRY")

    replies = iter((
        SimpleNamespace(returncode=0, stdout=b'{"task":"DEMAND_READY","journal":"COMPLETE","d5":"ENABLED_ATTESTED"}\r\n'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"DEMAND_READY","journal":"MISMATCH","d5":"ENABLED_ATTESTED"}\n'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"CONFLICT_LEGACY_ARGS","journal":"FRESH","d5":"UNVERIFIED_EXE"}\n'),
        SimpleNamespace(returncode=0, stdout=b"WINDOWS_OWNER_CONTEXT_UNVERIFIED\r\n"),
        SimpleNamespace(returncode=0, stdout=b'{"error":"WINDOWS_OWNER_CONTEXT_UNVERIFIED"}\n'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"PRIVATE_LEAK","journal":"FRESH","d5":"ABSENT"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"DEMAND_READY","journal":"FRESH","d5":"ABSENT","extra":"secret"}'),
        SimpleNamespace(returncode=1, stdout=b'{"task":"DEMAND_READY","journal":"FRESH","d5":"ABSENT"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"DEMAND_READY","journal":"COMPLETE","d5":"ENABLED_ATTESTED","backup":"VALID_BUT_UNBOUND"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"ABSENT","journal":"FRESH","d5":"ABSENT","backup":"JOURNAL_ABSENT"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"ABSENT","journal":"UNVERIFIED","d5":"ABSENT","backup":"C:/PRIVATE/backup.xml"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"ABSENT","journal":"FRESH","d5":"ABSENT","backup":"JOURNAL_ABSENT","backup":"VALID_BUT_UNBOUND"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"ABSENT","journal":"FRESH","d5":"ABSENT","backup":[]}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"ABSENT","journal":"FRESH","d5":"ABSENT"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"DEMAND_READY","journal":"FRESH","d5":"UNVERIFIED_EXE_PATH","d5_isolation":"VERIFIED"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"DEMAND_READY","journal":"FRESH","d5":"UNVERIFIED_MULTIPLE","d5_isolation":"VERIFIED"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"DEMAND_READY","journal":"FRESH","d5":"UNVERIFIED_EXE_PATH","d5_isolation":"VERIFIED"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"CONFLICT_BASE_ACL","journal":"FRESH+RESET_INCOMPLETE_IMAGE_MATCH","d5":"UNVERIFIED_EXE_PATH"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"DEMAND_READY","journal":"FRESH+PRIVATE","d5":"DISABLED_ATTESTED"}'),
        SimpleNamespace(returncode=0, stdout=b'{"task":"DEMAND_READY","journal":"FRESH","d5":"DISABLED_ATTESTED"}'),
    ))
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        assert "GITHUB_TOKEN" not in kwargs["env"]
        return next(replies)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert ca._clean_reconcile_read(owner, target, candidates) == {
        "task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED",
    }
    assert ca._clean_reconcile_read(owner, target, candidates) == {
        "task": "DEMAND_READY", "journal": "MISMATCH", "d5": "ENABLED_ATTESTED",
    }
    assert ca._clean_reconcile_read(owner, target, candidates) == {
        "task": "CONFLICT_LEGACY_ARGS", "journal": "FRESH", "d5": "UNVERIFIED_EXE",
    }
    assert ca._clean_reconcile_read(owner, target, candidates) == {"error": "WINDOWS_OWNER_CONTEXT_UNVERIFIED"}
    assert ca._clean_reconcile_read(owner, target, candidates) == {"error": "WINDOWS_OWNER_CONTEXT_UNVERIFIED"}
    fallback = {"task": "UNAVAILABLE", "journal": "UNVERIFIED", "d5": "UNVERIFIED"}
    for _ in range(3):
        assert ca._clean_reconcile_read(owner, target, candidates) == fallback
    assert ca._clean_reconcile_read(owner, target, candidates, forensic=True) == {
        "task": "DEMAND_READY", "journal": "COMPLETE", "d5": "ENABLED_ATTESTED", "backup": "VALID_BUT_UNBOUND",
    }
    assert ca._clean_reconcile_read(owner, target, candidates, forensic=True) == {
        "task": "ABSENT", "journal": "FRESH", "d5": "ABSENT", "backup": "JOURNAL_ABSENT",
    }
    for _ in range(4):
        assert ca._clean_reconcile_read(owner, target, candidates, forensic=True) == {
            **fallback, "backup": "NO_TRUSTED_1270_CUSTODY",
        }

    args, kwargs = calls[0]
    assert args[0] == str(pwsh_7)
    assert len(subprocess.list2cmdline(args)) < 512
    assert kwargs["input"] == ca._CLEAN_9444_TASK_RECONCILE_SCRIPT.encode("utf-8")
    _, forensic_kwargs = calls[-1]
    assert forensic_kwargs["input"] == ca._CLEAN_9444_FORENSIC_READ_SCRIPT.encode("utf-8")
    assert forensic_kwargs["env"]["AI_COMMERCE_TASK_REGISTRY"] == ca._CLEAN_9444_REGISTRY
    assert kwargs["env"]["AI_COMMERCE_TASK_HISTORICAL_WORKDIR"] == str(historical)
    assert kwargs["env"]["AI_COMMERCE_TASK_LEGACY_ARGUMENTS"] != ""
    specs = json.loads(kwargs["env"]["AI_COMMERCE_TASK_TRUSTED_POWERSHELLS"])
    assert [s["path"] for s in specs] == [str(pwsh_7), str(pwsh_77)]
    assert all(len(s["demand_sha256"]) == 64 for s in specs)
    project_target = ca._ConfiguredDemandTarget(
        target.executable, local / "AI-Commerce" / "ProjectChrome", target.profile_directory,
        target.endpoint, target.port, local / "config.json", "a" * 64)
    assert ca._clean_reconcile_read(owner, target, candidates, project_target=project_target) == {
        "task": "DEMAND_READY", "journal": "FRESH", "d5": "UNVERIFIED_EXE_PATH", "d5_isolation": "VERIFIED",
    }
    assert calls[-1][1]["env"]["AI_COMMERCE_PROJECT_DEMAND_PROFILE"] == str(project_target.user_data_dir)
    assert ca._clean_reconcile_read(owner, target, candidates, project_target=project_target) == fallback
    assert ca._clean_reconcile_read(owner, target, candidates) == fallback
    assert ca._clean_reconcile_read(owner, target, candidates, inspect_reset=True) == {
        "task": "CONFLICT_BASE_ACL", "journal": "FRESH+RESET_INCOMPLETE_IMAGE_MATCH", "d5": "UNVERIFIED_EXE_PATH",
    }
    assert calls[-1][1]["input"] == ca._CLEAN_9444_RESET_PROBE_SCRIPT.encode("utf-8")
    for _ in range(2):
        assert ca._clean_reconcile_read(owner, target, candidates, inspect_reset=True) == {
            **fallback, "journal": "UNVERIFIED+RESET_UNVERIFIED",
        }


_OFFLINE_SUPERVISOR_IDENTITY = r"""
function Set-FakeSupervisorIdentity($task) {
    $task.Definition.Principal.Id = 'WakeHubSupervisorOwner'
    $task.Definition.Actions.Context = 'WakeHubSupervisorOwner'
    $task.Definition.Actions.Entry.Arguments = $env:AI_COMMERCE_9444_SUPERVISOR_PRIOR_ARGUMENTS
    $task.Definition.Actions.Entry.Path = $env:AI_COMMERCE_9444_SUPERVISOR_IMAGE
    $task.Definition.Actions.Entry.WorkingDirectory = $env:AI_COMMERCE_9444_SUPERVISOR_ROOT
    $task.Definition.Settings.ExecutionTimeLimit = 'PT0S'
    $task.Definition.Settings | Add-Member NoteProperty Compatibility 2
}
"""


def _offline_supervisor_pins():
    from ai_commerce.hostops_v3 import personal

    root = Path(r"C:\Fixture\Protected Workspace")
    deps = Path(r"C:\Fixture\venv\Lib\site-packages")
    return {
        "AI_COMMERCE_9444_SUPERVISOR_IMAGE": r"C:\Fixture\Python\pythonw.exe",
        "AI_COMMERCE_9444_SUPERVISOR_ROOT": str(root),
        "AI_COMMERCE_9444_SUPERVISOR_ARGUMENTS": personal._supervisor_registration_arguments(
            root, deps, personal._SUPERVISOR_BOOTSTRAP),
        "AI_COMMERCE_9444_SUPERVISOR_PRIOR_ARGUMENTS": personal._supervisor_registration_arguments(
            root, deps, personal._SUPERVISOR_BOOTSTRAP_PRIOR),
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell post-UNKNOWN reconciler")
@pytest.mark.parametrize("case, expected_task, expected_journal, expected_d5", [
    ("demand_ready_complete_d5_pwsh7_enabled", "DEMAND_READY", "COMPLETE", "ENABLED_ATTESTED"),
    ("demand_ready_77_complete_d5_disabled", "DEMAND_READY", "COMPLETE", "DISABLED_ATTESTED"),
    ("demand_ready_fresh_d5_absent", "DEMAND_READY", "FRESH", "ABSENT"),
    ("demand_ready_rollback_only_partial", "DEMAND_READY", "ROLLBACK_ONLY", "ENABLED_ATTESTED"),
    ("demand_ready_complete_only", "DEMAND_READY", "COMPLETE_ONLY", "ENABLED_ATTESTED"),
    ("demand_ready_corrupt_journal", "DEMAND_READY", "UNVERIFIED", "ENABLED_ATTESTED"),
    ("forensic_invalid_complete_valid_rollback", "DEMAND_READY", "UNVERIFIED", "ENABLED_ATTESTED"),
    ("forensic_standalone_xml_in_journal", "DEMAND_READY", "UNVERIFIED", "ENABLED_ATTESTED"),
    ("rollback_valid_json_invalid_xml_and_sddl", "DEMAND_READY", "UNVERIFIED", "ENABLED_ATTESTED"),
    ("rollback_json_extra_key", "DEMAND_READY", "UNVERIFIED", "ENABLED_ATTESTED"),
    ("rollback_json_duplicate_key", "DEMAND_READY", "UNVERIFIED", "ENABLED_ATTESTED"),
    ("rollback_xml_dtd_xxe", "DEMAND_READY", "UNVERIFIED", "ENABLED_ATTESTED"),
    ("rollback_wrong_sddl_owner", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("rollback_wrong_sddl_acl", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("rollback_foreign_task_uri", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("rollback_wrong_sid", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("rollback_wrong_action_args", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("rollback_wrong_action_pwsh", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("rollback_wrong_action_workdir", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("rollback_duplicate_action", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("rollback_wrong_trigger_pt5m", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("rollback_wrong_trigger_type", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("fresh_journal_unexpected_value", "DEMAND_READY", "MISMATCH", "ENABLED_ATTESTED"),
    ("legacy_pt1m_fresh_d5_pwsh7", "LEGACY_PT1M_READY", "FRESH", "ENABLED_ATTESTED"),
    ("legacy_pt1m_rollback_only_partial", "LEGACY_PT1M_READY", "ROLLBACK_ONLY", "ENABLED_ATTESTED"),
    ("legacy_pt1m_complete_mismatch", "LEGACY_PT1M_READY", "COMPLETE", "ENABLED_ATTESTED"),
    ("demand_disabled", "DEMAND_DISABLED", "COMPLETE", "ENABLED_ATTESTED"),
    ("demand_not_ready_running", "DEMAND_NOT_READY", "COMPLETE", "ENABLED_ATTESTED"),
    ("demand_runtime_unsigned", "DEMAND_RUNTIME_BAD", "COMPLETE", "ENABLED_ATTESTED"),
    ("legacy_disabled", "LEGACY_PT1M_DISABLED", "FRESH", "ENABLED_ATTESTED"),
    ("legacy_not_ready_queued", "LEGACY_PT1M_NOT_READY", "FRESH", "ENABLED_ATTESTED"),
    ("task_absent", "ABSENT", "FRESH", "ENABLED_ATTESTED"),
    ("multiple_wakehub_candidates", "MULTIPLE_CANDIDATES", "COMPLETE", "ENABLED_ATTESTED"),
    ("canonical_supervisor", "DEMAND_READY", "COMPLETE", "ENABLED_ATTESTED"),
    ("supervisor_moved", "MULTIPLE_CANDIDATES", "COMPLETE", "ENABLED_ATTESTED"),
    ("supervisor_wrong_owner", "DEMAND_READY", "COMPLETE", "ENABLED_ATTESTED"),
    ("supervisor_wrong_action", "MULTIPLE_CANDIDATES", "COMPLETE", "ENABLED_ATTESTED"),
    ("supervisor_claim", "MULTIPLE_CANDIDATES", "COMPLETE", "ENABLED_ATTESTED"),
    ("rogue_aicommerce_9444_candidate", "MULTIPLE_CANDIDATES", "COMPLETE", "ENABLED_ATTESTED"),
    ("benign_ef02_task_with_9444_timestamp", "DEMAND_READY", "COMPLETE", "ENABLED_ATTESTED"),
    ("malicious_trigger_two_triggers", "CONFLICT_TRIGGER_COUNT", "FRESH", "ENABLED_ATTESTED"),
    ("malicious_trigger_pt5m", "CONFLICT_LEGACY_TRIGGER_PT1M", "FRESH", "ENABLED_ATTESTED"),
    ("malicious_trigger_daily", "CONFLICT_LEGACY_TRIGGER_TYPE", "FRESH", "ENABLED_ATTESTED"),
    ("wrong_owner_sddl", "DEMAND_READY", "FRESH", "ENABLED_ATTESTED"),
    ("wrong_acl_sddl", "DEMAND_READY", "FRESH", "ENABLED_ATTESTED"),
    ("mapped_acl_sddl", "DEMAND_READY", "FRESH", "ENABLED_ATTESTED"),
    ("reordered_acl_sddl", "DEMAND_READY", "FRESH", "ENABLED_ATTESTED"),
    *((case, "DEMAND_READY", "FRESH", "ENABLED_ATTESTED") for case in (
        "inherited_acl_sddl", "deny_acl_sddl", "missing_ace_sddl", "partial_ace_sddl", "duplicate_ace_sddl",
    )),
    ("unreadable_task_sddl", "DEMAND_READY", "FRESH", "ENABLED_ATTESTED"),
    ("malformed_task_sddl", "DEMAND_READY", "FRESH", "ENABLED_ATTESTED"),
    ("wrong_principal_runlevel", "CONFLICT_BASE_PRINCIPAL", "FRESH", "ENABLED_ATTESTED"),
    ("wrong_action_count", "CONFLICT_BASE_ACTION", "FRESH", "ENABLED_ATTESTED"),
    ("wrong_settings_limit", "CONFLICT_BASE_SETTINGS", "FRESH", "ENABLED_ATTESTED"),
    ("foreign_moved_wakehub_task", "FOREIGN_CANDIDATE", "FRESH", "ENABLED_ATTESTED"),
    ("demand_pwsh77_direct_path", "CONFLICT_DEMAND_PWSH_PATH", "FRESH", "ENABLED_ATTESTED"),
    ("demand_untrusted_path", "CONFLICT_DEMAND_PATH", "FRESH", "ENABLED_ATTESTED"),
    ("demand_workdir_mismatch", "CONFLICT_DEMAND_WORKDIR", "FRESH", "ENABLED_ATTESTED"),
    ("demand_args_mismatch", "CONFLICT_DEMAND_ARGS", "FRESH", "ENABLED_ATTESTED"),
    ("demand_pwsh_untrusted", "CONFLICT_DEMAND_PWSH", "FRESH", "ENABLED_ATTESTED"),
    ("legacy_wrong_trigger_owner", "LEGACY_PT1M_READY", "FRESH", "ENABLED_ATTESTED"),
    ("legacy_trigger_delay", "CONFLICT_LEGACY_TRIGGER_CFG", "FRESH", "ENABLED_ATTESTED"),
    ("legacy_untrusted_exe", "CONFLICT_LEGACY_PATH", "FRESH", "ENABLED_ATTESTED"),
    ("legacy_pwsh77_args_mismatch", "CONFLICT_LEGACY_ARGS", "FRESH", "ENABLED_ATTESTED"),
    ("legacy_pwsh77_workdir_mismatch", "CONFLICT_LEGACY_WORKDIR", "FRESH", "ENABLED_ATTESTED"),
    ("d5_pwsh_unverified_unsigned", "DEMAND_READY", "COMPLETE", "UNVERIFIED_EXE"),
    ("d5_untrusted_exe_powershell51", "DEMAND_READY", "COMPLETE", "UNVERIFIED_EXE_PATH"),
    ("d5_stale_isolated", "DEMAND_READY", "FRESH", "UNVERIFIED_EXE_PATH"),
    ("d5_stale_disabled", "DEMAND_READY", "FRESH", "UNVERIFIED_EXE_PATH"),
    ("d5_stale_acl", "DEMAND_READY", "COMPLETE", "UNVERIFIED_ACL"),
    ("d5_stale_principal", "DEMAND_READY", "COMPLETE", "UNVERIFIED_PRINCIPAL"),
    ("d5_stale_busy", "DEMAND_READY", "COMPLETE", "UNVERIFIED_EXE_PATH"),
    ("d5_stale_foreign", "DEMAND_READY", "COMPLETE", "UNVERIFIED_EXE_PATH"),
    ("d5_stale_project_profile", "DEMAND_READY", "COMPLETE", "UNVERIFIED_EXE_PATH"),
    ("d5_stale_9444_claim", "MULTIPLE_CANDIDATES", "COMPLETE", "UNVERIFIED_EXE_PATH"),
    ("d5_pwsh_script_9444_contamination", "DEMAND_READY", "COMPLETE", "UNVERIFIED_SCRIPT"),
    ("d5_pwsh_script_malicious_ast", "DEMAND_READY", "COMPLETE", "UNVERIFIED_SCRIPT"),
    ("d5_pwsh_script_bad_custody", "DEMAND_READY", "COMPLETE", "UNVERIFIED_CUSTODY"),
    ("d5_pwsh_bad_flags", "DEMAND_READY", "COMPLETE", "UNVERIFIED_ACTION"),
    ("d5_disabled_contaminated_acl", "DEMAND_READY", "COMPLETE", "UNVERIFIED_ACL"),
    ("d5_wrong_principal", "DEMAND_READY", "COMPLETE", "UNVERIFIED_PRINCIPAL"),
    ("d5_wrong_trigger_pt1m", "DEMAND_READY", "COMPLETE", "UNVERIFIED_TRIGGER"),
    ("d5_disabled_active_instance", "DEMAND_READY", "COMPLETE", "UNVERIFIED_STATE"),
    ("d5_multiple_candidates", "DEMAND_READY", "COMPLETE", "UNVERIFIED_MULTIPLE"),
    ("d5_moved_subfolder", "DEMAND_READY", "COMPLETE", "UNVERIFIED_MOVED"),
    ("d5_xml_contaminated", "MULTIPLE_CANDIDATES", "COMPLETE", "UNVERIFIED_BASE"),
    *((case, "DEMAND_READY", f"FRESH+{state}", "ENABLED_ATTESTED") for case, state in (
        ("reset_absent", "RESET_ABSENT"),
        ("reset_empty", "RESET_INCOMPLETE"),
        ("reset_backup_only", "RESET_INCOMPLETE_IMAGE_MATCH"),
        ("reset_complete", "RESET_COMPLETE_IMAGE_MATCH"),
        ("reset_acl_drift", "RESET_COMPLETE_IMAGE_DRIFT"),
        ("reset_marker_drift", "RESET_COMPLETE_IMAGE_MATCH_MARKER_DRIFT"),
        ("reset_wrong_owner", "RESET_COMPLETE_IMAGE_DRIFT"),
        ("reset_wrong_task", "RESET_UNVERIFIED"),
        ("reset_malformed", "RESET_UNVERIFIED"),
        ("reset_journal_changes", "RESET_UNVERIFIED"),
        ("reset_task_changes", "RESET_UNVERIFIED"),
    )),
])
def test_clean_9444_reconcile_script_offline(case, expected_task, expected_journal, expected_d5):
    import hashlib
    real_pwsh = ca._powershell()
    historical_dir = ca._historical_legacy_workdir()
    assert historical_dir is not None and historical_dir.is_dir()
    alt_slot = "7" if real_pwsh.parent.name.casefold() == "7.7" else "7.7"
    alt_pwsh = real_pwsh.parent.parent / alt_slot / "pwsh.exe"
    demand_args_0 = "demand-args-0"
    demand_args_1 = "demand-args-1"
    specs = json.dumps([
        {
            "path": str(real_pwsh),
            "dir": str(real_pwsh.parent),
            "demand_sha256": hashlib.sha256(demand_args_0.encode("utf-8")).hexdigest(),
        },
        {
            "path": str(alt_pwsh),
            "dir": str(alt_pwsh.parent),
            "demand_sha256": hashlib.sha256(demand_args_1.encode("utf-8")).hexdigest(),
        },
    ])
    raw_root = None
    for _ in range(8):
        candidate = tempfile.mkdtemp(prefix="d5_reconcile_")
        resolved_candidate = str(Path(candidate).resolve())
        if not re.search(r"(?<![0-9])9444(?![0-9])", resolved_candidate):
            raw_root = candidate
            break
        shutil.rmtree(candidate, ignore_errors=True)
    assert raw_root is not None
    d5_root = Path(raw_root).resolve() / "d5-launcher"
    d5_dir = d5_root / "scripts"
    d5_script = d5_dir / "start-d5-cdp.ps1"
    good_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'\n"
        "$profileDir = Join-Path $env:LOCALAPPDATA 'AI-Commerce\\D5-Chrome-9333'\n"
        "$existing = Get-NetTCPConnection -LocalPort 9333 -State Listen -ErrorAction SilentlyContinue\n"
        "if ($existing) { exit 0 }\n"
        "Start-Process -FilePath $chrome -ArgumentList @('--remote-debugging-port=9333',"
        "'--remote-debugging-address=127.0.0.1',\"--user-data-dir=$profileDir\",'--profile-directory=Default')\n"
    )
    bad_script = "# mentions 9444\n" + good_script
    malicious_script = "Invoke-WebRequest 'https://example.invalid'\n" + good_script
    try:
        d5_dir.mkdir(parents=True)
        script_body = (
            bad_script if case == "d5_pwsh_script_9444_contamination"
            else malicious_script if case == "d5_pwsh_script_malicious_ast"
            else good_script
        )
        if case == "d5_stale_project_profile":
            script_body = script_body.replace("D5-Chrome-9333", "ProjectChrome\\UserData")
        d5_script.write_text(script_body, encoding="utf-8")
        reset_probe = case.startswith("reset_")
        script = ca._CLEAN_9444_RESET_PROBE_SCRIPT if reset_probe else ca._CLEAN_9444_TASK_RECONCILE_SCRIPT
        functions = script.split("\nfunction Read-Registration", 1)[1]
        fixture = r"""
$ErrorActionPreference = 'Stop'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$session = [Diagnostics.Process]::GetCurrentProcess().SessionId
$sddl = 'O:' + $sid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')'
$action = [pscustomobject]@{
    Type = 0; Path = 'C:\Owner\pythonw.exe'; Arguments = 'demand-args-0'; WorkingDirectory = 'C:\Owner'
}
$expected = [pscustomobject]@{
    Principal = [pscustomobject]@{ Id = 'WakeHubOwner'; UserId = $sid; LogonType = 3; RunLevel = 0; GroupId = $null }
    Settings = [pscustomobject]@{
        AllowDemandStart = $true; AllowHardTerminate = $true; DisallowStartIfOnBatteries = $false
        Enabled = $true; ExecutionTimeLimit = 'PT45S'; Hidden = $false; MultipleInstances = 2
        RestartCount = 0; RestartInterval = $null; RunOnlyIfIdle = $false
        RunOnlyIfNetworkAvailable = $false; StartWhenAvailable = $false
        StopIfGoingOnBatteries = $false; WakeToRun = $false; DeleteExpiredTaskAfter = $null
    }
    Actions = [pscustomobject]@{ Context = 'WakeHubOwner'; Entry = $action }
    Triggers = [pscustomobject]@{ Count = 0 }
}
$localRoot = [Environment]::GetFolderPath('LocalApplicationData')
$aiRoot = Join-Path $localRoot 'AI-Commerce'
$cleanProfile = Join-Path $aiRoot 'WakeHub-9444-Clean'
$d5Profile = Join-Path $aiRoot 'D5-Chrome-9333'
$chromePath = 'C:\Program Files\Google\Chrome\Application\chrome.exe'
$historicalWorkDir = $env:TEST_HISTORICAL_WORKDIR
$env:AI_COMMERCE_TASK_PROFILE_DIR = $cleanProfile
$env:AI_COMMERCE_TASK_CHROME_EXECUTABLES = (@($chromePath) | ConvertTo-Json -Compress)
$env:AI_COMMERCE_TASK_LEGACY_ARGUMENTS = 'legacy'
$trustedPowerShellSpecs = @($env:AI_COMMERCE_TASK_TRUSTED_POWERSHELLS | ConvertFrom-Json)
$trustedPowerShellPaths = @($trustedPowerShellSpecs | ForEach-Object { [string]$_.path })
$trustedPowerShellDirs = @($trustedPowerShellSpecs | ForEach-Object { [string]$_.dir })
$installOwnerSids = @(
    'S-1-5-18', 'S-1-5-32-544',
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
)
$name = 'AI-Commerce-WakeHub-9444-Clean-' + $sid
$script:d5ScriptPath = $env:TEST_D5_SCRIPT_PATH
$script:d5RootDir = $env:TEST_D5_ROOT_DIR
$script:writes = 0
$script:regWrites = 0
$script:runCalls = 0

$ownerRule = [Security.AccessControl.FileSystemAccessRule]::new(
    [Security.Principal.SecurityIdentifier]::new($sid), 'FullControl', 'Allow')
$sysRule = [Security.AccessControl.FileSystemAccessRule]::new(
    [Security.Principal.SecurityIdentifier]::new('S-1-5-18'), 'FullControl', 'Allow')
$admRule = [Security.AccessControl.FileSystemAccessRule]::new(
    [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'), 'FullControl', 'Allow')
function Set-ProtectedAcl($targetPath, $isFile) {
    $sec = if ($isFile) { [Security.AccessControl.FileSecurity]::new() }
           else { [Security.AccessControl.DirectorySecurity]::new() }
    $sec.SetAccessRuleProtection($true, $false)
    $sec.AddAccessRule($ownerRule)
    $sec.AddAccessRule($sysRule)
    $sec.AddAccessRule($admRule)
    if ($isFile) { [IO.FileSystemAclExtensions]::SetAccessControl([IO.FileInfo]::new($targetPath), $sec) }
    else { [IO.FileSystemAclExtensions]::SetAccessControl([IO.DirectoryInfo]::new($targetPath), $sec) }
}
Set-ProtectedAcl $script:d5RootDir $false
Set-ProtectedAcl ([IO.Path]::GetDirectoryName($script:d5ScriptPath)) $false
Set-ProtectedAcl $script:d5ScriptPath $true

function New-LegacyRollbackXml(
    $uri = ('\' + $name),
    $ownerSid = $sid,
    $cmdPath = $trustedPowerShellPaths[0],
    $cmdArgs = 'legacy',
    $workDir = $trustedPowerShellDirs[0],
    $interval = 'PT1M',
    $triggerTag = 'LogonTrigger',
    $extraAction = ''
) {
    $esc = { param($v) [Security.SecurityElement]::Escape([string]$v) }
    $triggerXml = if ($triggerTag -ceq 'LogonTrigger') {
        "<LogonTrigger><Repetition><Interval>$(& $esc $interval)</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><ExecutionTimeLimit>PT72H</ExecutionTimeLimit><Enabled>true</Enabled><UserId>$(& $esc $ownerSid)</UserId></LogonTrigger>"
    } else {
        "<$triggerTag><Repetition><Interval>$(& $esc $interval)</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><Enabled>true</Enabled><StartBoundary>2026-11-21T00:00:00</StartBoundary></$triggerTag>"
    }
    return '<?xml version="1.0" encoding="UTF-16"?>' +
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">' +
        "<RegistrationInfo><Date>2026-11-20T10:00:00</Date><URI>$(& $esc $uri)</URI></RegistrationInfo>" +
        "<Triggers>$triggerXml</Triggers>" +
        "<Principals><Principal id=`"WakeHubOwner`"><UserId>$(& $esc $ownerSid)</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>" +
        '<Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><AllowHardTerminate>true</AllowHardTerminate><StartWhenAvailable>false</StartWhenAvailable><RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable><AllowStartOnDemand>true</AllowStartOnDemand><Enabled>true</Enabled><Hidden>false</Hidden><RunOnlyIfIdle>false</RunOnlyIfIdle><WakeToRun>false</WakeToRun><ExecutionTimeLimit>PT45S</ExecutionTimeLimit><Priority>7</Priority></Settings>' +
        "<Actions Context=`"WakeHubOwner`"><Exec><Command>$(& $esc $cmdPath)</Command><Arguments>$(& $esc $cmdArgs)</Arguments><WorkingDirectory>$(& $esc $workDir)</WorkingDirectory></Exec>$extraAction</Actions>" +
        '</Task>'
}

function New-FakeWakeTask($demand, $argsText = 'demand-args-0', $enabled = $true, $state = 3, $instances = 0,
                          $legacyPath = $trustedPowerShellPaths[0], $legacyDir = $trustedPowerShellDirs[0],
                          $trigCount = $null, $trigType = 9, $interval = 'PT1M', $taskName = $name) {
    $t = [pscustomobject]@{ Type = $trigType; Enabled = $true; UserId = $sid
        Repetition = [pscustomobject]@{ Interval = $interval } }
    $a = if ($demand) {
        [pscustomobject]@{ Type = 0; Path = $action.Path; Arguments = $argsText; WorkingDirectory = $action.WorkingDirectory }
    } else {
        [pscustomobject]@{ Type = 0; Path = $legacyPath; Arguments = 'legacy'; WorkingDirectory = $legacyDir }
    }
    $actions = [pscustomobject]@{ Count = 1; Context = 'WakeHubOwner'; Entry = $a }
    $actions | Add-Member ScriptMethod Item { $this.Entry }
    $tc = if ($null -ne $trigCount) { $trigCount } else { [int](!$demand) }
    $triggers = [pscustomobject]@{ Count = $tc; Entry = $t }
    $triggers | Add-Member ScriptMethod Item { $this.Entry }
    $settings = $expected.Settings.PSObject.Copy()
    $settings.Enabled = $enabled
    $task = [pscustomobject]@{ Name = $taskName; Path = '\' + $taskName
        Enabled = $enabled; State = $state; Instances = $instances
        Xml = '<Task><URI>\' + $taskName + '</URI></Task>'; Sddl = $sddl
        Definition = [pscustomobject]@{ Principal = $expected.Principal.PSObject.Copy()
            Settings = $settings; Actions = $actions; Triggers = $triggers } }
    $task | Add-Member ScriptMethod GetSecurityDescriptor { $this.Sddl }
    $task | Add-Member ScriptMethod GetInstances { [pscustomobject]@{ Count = $this.Instances } }
    $task | Add-Member ScriptMethod RunEx { $script:runCalls++; throw 'Never run task' }
    return $task
}

function New-FakeD5Task($enabled = $true, $state = 3, $exePath = $chromePath, $argsOverride = $null,
                        $workDir = $null, $d5Sddl = $sddl, $instances = 0, $taskName = 'AI-Commerce-D5-CDP-AtLogon') {
    $t = [pscustomobject]@{ Type = 9; Enabled = $enabled; UserId = $sid
        Repetition = [pscustomobject]@{ Interval = $null; Duration = $null } }
    $argsText = if ($null -ne $argsOverride) { $argsOverride } else {
        '--remote-debugging-port=9333 --remote-debugging-address=127.0.0.1 ' +
        '--user-data-dir="' + $d5Profile + '" --profile-directory=Default --no-first-run'
    }
    $a = [pscustomobject]@{ Type = 0; Path = $exePath; Arguments = $argsText; WorkingDirectory = $workDir }
    $actions = [pscustomobject]@{ Count = 1; Context = 'D5Owner'; Entry = $a }
    $actions | Add-Member ScriptMethod Item { $this.Entry }
    $triggers = [pscustomobject]@{ Count = 1; Entry = $t }
    $triggers | Add-Member ScriptMethod Item { $this.Entry }
    $principal = [pscustomobject]@{ Id = 'D5Owner'; UserId = $sid; LogonType = 3; RunLevel = 0; GroupId = $null }
    $task = [pscustomobject]@{ Name = $taskName; Enabled = $enabled; State = $state; Instances = $instances
        LastRunTime = [datetime]'1999-11-30'; LastTaskResult = 0x41303
        Xml = '<Task><RegistrationInfo><URI>\' + $taskName + '</URI></RegistrationInfo></Task>'
        Sddl = $d5Sddl; Definition = [pscustomobject]@{ Principal = $principal
            Settings = [pscustomobject]@{}; Actions = $actions; Triggers = $triggers } }
    $task | Add-Member ScriptMethod GetSecurityDescriptor { $this.Sddl }
    $task | Add-Member ScriptMethod GetInstances { [pscustomobject]@{ Count = $this.Instances } }
    return $task
}

$pwshFileArgs = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $script:d5ScriptPath + '"'
$validLegacyXml = New-LegacyRollbackXml
$validRollback = (@{ Xml = $validLegacyXml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
$script:current = New-FakeWakeTask $true 'demand-args-0'
$script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] -argsOverride $pwshFileArgs
$script:extraTasks = @()
$script:subFolderTasks = @()
$script:values = @{ DemandMigrationRollback = $validRollback; DemandMigrationComplete = 1 }

if ($case -eq 'canonical_supervisor' -or $case -like 'supervisor_*' -or $case -eq 'd5_stale_isolated') {
    $supervisor = New-FakeWakeTask -demand $true -state 4 -instances 1 -taskName 'AI-Commerce-WakeHub-Supervisor'
    Set-FakeSupervisorIdentity $supervisor
    if ($case -eq 'canonical_supervisor') {
        $supervisor.Definition.Actions.Entry.Arguments = $env:AI_COMMERCE_9444_SUPERVISOR_ARGUMENTS
    }
    $script:extraTasks = @($supervisor)
    if ($case -eq 'supervisor_moved') {
        $supervisor.Path = '\Other\' + $supervisor.Name
        $script:extraTasks = @()
        $script:subFolderTasks = @($supervisor)
    }
    if ($case -eq 'supervisor_wrong_owner') { $supervisor.Sddl = $sddl.Replace('O:' + $sid, 'O:SY') }
    if ($case -eq 'supervisor_wrong_action') { $supervisor.Definition.Actions.Entry.Arguments += ' extra' }
    if ($case -eq 'supervisor_claim') { $supervisor.Xml = '<Task>--remote-debugging-port=9444</Task>' }
}
if ($case -like 'd5_stale_*') {
    $env:AI_COMMERCE_PROJECT_DEMAND_PROFILE = Join-Path $aiRoot 'ProjectChrome\UserData'
    $script:stalePath = Join-Path ([IO.Path]::GetDirectoryName($trustedPowerShellDirs[0])) '7.999999\pwsh.exe'
    $oldPath = if ($case -in @('d5_stale_foreign', 'd5_stale_disabled')) { 'C:\Foreign\pwsh.exe' } else { $script:stalePath }
    $script:d5 = New-FakeD5Task -exePath $oldPath -argsOverride $pwshFileArgs `
        -instances ([int]($case -eq 'd5_stale_busy'))
    if ($case -eq 'd5_stale_isolated') { $script:values = @{ AutostartPending = 1 } }
    if ($case -eq 'd5_stale_disabled') {
        $script:d5.Enabled = $false
        $script:d5.State = 1
        $script:d5.LastTaskResult = 1
        $script:values = @{}
    }
    if ($case -eq 'd5_stale_acl') { $script:d5.Sddl = '' }
    if ($case -eq 'd5_stale_principal') { $script:d5.Definition.Principal.UserId = 'S-1-5-21-101-202-303-987654' }
    if ($case -eq 'd5_stale_9444_claim') { $script:d5.Xml = '<Task>--remote-debugging-port=9444</Task>' }
}

switch ($case) {
    'demand_ready_77_complete_d5_disabled' {
        $script:current = New-FakeWakeTask $true 'demand-args-1'
        $script:d5 = New-FakeD5Task -enabled $false -state 1
        $legacy77Xml = New-LegacyRollbackXml -cmdPath $trustedPowerShellPaths[1] -workDir $historicalWorkDir
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $legacy77Xml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'demand_ready_fresh_d5_absent' {
        $script:values = @{}
        $script:d5 = $null
    }
    'demand_ready_rollback_only_partial' {
        $script:values = @{ DemandMigrationRollback = $validRollback }
    }
    'demand_ready_complete_only' {
        $script:values = @{ DemandMigrationComplete = 1 }
    }
    'demand_ready_corrupt_journal' {
        $script:values = @{ DemandMigrationRollback = 'not-json'; DemandMigrationComplete = 1 }
    }
    'forensic_invalid_complete_valid_rollback' {
        $script:values = @{ DemandMigrationRollback = $validRollback; DemandMigrationComplete = '1' }
    }
    'forensic_standalone_xml_in_journal' {
        $script:values = @{ DemandMigrationRollback = $validLegacyXml; DemandMigrationComplete = 1 }
    }
    'rollback_valid_json_invalid_xml_and_sddl' {
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = 'invalid-task-xml'; SecurityDescriptor = 'invalid-security-descriptor' } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_json_extra_key' {
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $validLegacyXml; SecurityDescriptor = $sddl; Extra = 'x' } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_json_duplicate_key' {
        $escapedXml = ($validLegacyXml | ConvertTo-Json -Compress)
        $escapedAcl = ($sddl | ConvertTo-Json -Compress)
        $script:values = @{
            DemandMigrationRollback = '{"Xml":"bad","Xml":' + $escapedXml + ',"SecurityDescriptor":' + $escapedAcl + '}'
            DemandMigrationComplete = 1
        }
    }
    'rollback_xml_dtd_xxe' {
        $dtdXml = '<?xml version="1.0"?><!DOCTYPE task [<!ENTITY xxe "bad">]>' + ($validLegacyXml -replace '^<\?xml[^?]*\?>', '')
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $dtdXml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_wrong_sddl_owner' {
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $validLegacyXml; SecurityDescriptor = $sddl.Replace('O:' + $sid, 'O:SY') } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_wrong_sddl_acl' {
        $badAcl = 'O:' + $sid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')(A;;GW;;;AU)'
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $validLegacyXml; SecurityDescriptor = $badAcl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_foreign_task_uri' {
        $foreignXml = New-LegacyRollbackXml -uri '\AI-Commerce-D5-CDP-AtLogon'
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $foreignXml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_wrong_sid' {
        $wrongSidXml = New-LegacyRollbackXml -ownerSid 'S-1-5-21-999-999-999-1001'
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $wrongSidXml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_wrong_action_args' {
        $wrongArgsXml = New-LegacyRollbackXml -cmdArgs 'other-args'
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $wrongArgsXml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_wrong_action_pwsh' {
        $wrongCmdXml = New-LegacyRollbackXml -cmdPath 'C:\Windows\System32\cmd.exe'
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $wrongCmdXml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_wrong_action_workdir' {
        $wrongDirXml = New-LegacyRollbackXml -workDir 'C:\Temp'
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $wrongDirXml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_duplicate_action' {
        $dupExec = '<Exec><Command>C:\Windows\System32\cmd.exe</Command><Arguments>/c echo hi</Arguments><WorkingDirectory>C:\Windows</WorkingDirectory></Exec>'
        $dupXml = New-LegacyRollbackXml -extraAction $dupExec
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $dupXml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_wrong_trigger_pt5m' {
        $pt5mXml = New-LegacyRollbackXml -interval 'PT5M'
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $pt5mXml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'rollback_wrong_trigger_type' {
        $timeTrigXml = New-LegacyRollbackXml -triggerTag 'TimeTrigger'
        $script:values = @{
            DemandMigrationRollback = (@{ Xml = $timeTrigXml; SecurityDescriptor = $sddl } | ConvertTo-Json -Compress)
            DemandMigrationComplete = 1
        }
    }
    'fresh_journal_unexpected_value' {
        $script:values = @{ UnexpectedJournalValue = 1 }
    }
    'legacy_pt1m_fresh_d5_pwsh7' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 $trustedPowerShellPaths[1] $historicalWorkDir
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[1] -argsOverride $pwshFileArgs -workDir $historicalWorkDir
        $script:values = @{}
    }
    'legacy_pt1m_rollback_only_partial' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 $trustedPowerShellPaths[1] $historicalWorkDir
        $script:values = @{ DemandMigrationRollback = $validRollback }
    }
    'legacy_pt1m_complete_mismatch' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 $trustedPowerShellPaths[0] $trustedPowerShellDirs[0]
    }
    'demand_disabled' {
        $script:current = New-FakeWakeTask $true 'demand-args-0' $false 1 0
    }
    'demand_not_ready_running' {
        $script:current = New-FakeWakeTask $true 'demand-args-0' $true 4 1
    }
    'demand_runtime_unsigned' { }
    'legacy_disabled' {
        $script:current = New-FakeWakeTask $false '' $false 1 0 $trustedPowerShellPaths[0] $trustedPowerShellDirs[0]
        $script:values = @{}
    }
    'legacy_not_ready_queued' {
        $script:current = New-FakeWakeTask $false '' $true 3 1 $trustedPowerShellPaths[0] $trustedPowerShellDirs[0]
        $script:values = @{}
    }
    'task_absent' {
        $script:current = $null
        $script:values = @{}
    }
    'multiple_wakehub_candidates' {
        $script:extraTasks = @(New-FakeWakeTask $true 'demand-args-0' $true 3 0 $trustedPowerShellPaths[0] $trustedPowerShellDirs[0] $null 9 'PT1M' 'AI-Commerce-WakeHub-9444-Clean-S-1-5-21-999')
    }
    'rogue_aicommerce_9444_candidate' {
        $rogue = [pscustomobject]@{
            Name = 'AI-Commerce-Rogue'
            Xml = '<Task><Actions><Exec><Arguments>--remote-debugging-port=9444</Arguments></Exec></Actions></Task>'
            Definition = [pscustomobject]@{ Actions = @([pscustomobject]@{ Type = 0; Arguments = '--remote-debugging-port=9444' }) }
        }
        $script:extraTasks = @($rogue)
    }
    'benign_ef02_task_with_9444_timestamp' {
        $ef02 = [pscustomobject]@{
            Name = 'AI-Commerce-EF02-Interactive'
            Xml = '<Task><RegistrationInfo><Date>2026-11-21T10:00:00.9444</Date></RegistrationInfo></Task>'
            Definition = [pscustomobject]@{ Actions = @([pscustomobject]@{ Type = 0; Arguments = 'C:\TOOL\ai-commerce-runner\EF02-Hidden-Runner.vbs' }) }
        }
        $script:extraTasks = @($ef02)
    }
    'malicious_trigger_two_triggers' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 $trustedPowerShellPaths[0] $trustedPowerShellDirs[0] 2
        $script:values = @{}
    }
    'malicious_trigger_pt5m' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 $trustedPowerShellPaths[0] $trustedPowerShellDirs[0] 1 9 'PT5M'
        $script:values = @{}
    }
    'malicious_trigger_daily' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 $trustedPowerShellPaths[0] $trustedPowerShellDirs[0] 1 2 'PT1M'
        $script:values = @{}
    }
    'wrong_owner_sddl' {
        $script:current = New-FakeWakeTask $true 'demand-args-0'
        $script:current.Sddl = $sddl.Replace('O:' + $sid, 'O:SY')
        $script:values = @{}
    }
    'wrong_acl_sddl' {
        $script:current = New-FakeWakeTask $true 'demand-args-0'
        $script:current.Sddl = 'O:' + $sid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')(A;;GW;;;AU)'
        $script:values = @{}
    }
    { $_ -in @('mapped_acl_sddl', 'reordered_acl_sddl', 'inherited_acl_sddl', 'deny_acl_sddl',
               'missing_ace_sddl', 'partial_ace_sddl', 'duplicate_ace_sddl') } {
        $script:current = New-FakeWakeTask $true 'demand-args-0'
        $script:values = @{}
        $script:current.Sddl = switch ($case) {
            'mapped_acl_sddl' { $sddl.Replace(';;GA;', ';;0x001f01ff;') }
            'reordered_acl_sddl' { 'O:' + $sid + 'D:P(A;;GA;;;BA)(A;;GA;;;' + $sid + ')(A;;GA;;;SY)' }
            'inherited_acl_sddl' { $sddl.Replace('(A;;GA;;;SY)', '(A;ID;GA;;;SY)') }
            'deny_acl_sddl' { $sddl.Replace('(A;;GA;;;SY)', '(D;;GA;;;SY)') }
            'missing_ace_sddl' { $sddl.Replace('(A;;GA;;;BA)', '') }
            'partial_ace_sddl' { $sddl.Replace('(A;;GA;;;BA)', '(A;;FR;;;BA)') }
            'duplicate_ace_sddl' { $sddl + '(A;;GA;;;BA)' }
        }
    }
    'unreadable_task_sddl' {
        $script:current | Add-Member -Force ScriptMethod GetSecurityDescriptor { throw 'private descriptor error' }
        $script:values = @{}
    }
    'malformed_task_sddl' {
        $script:current.Sddl = 'invalid security descriptor'
        $script:values = @{}
    }
    'wrong_principal_runlevel' {
        $script:current = New-FakeWakeTask $true 'demand-args-0'
        $script:current.Definition.Principal.RunLevel = 1
        $script:values = @{}
    }
    'wrong_action_count' {
        $script:current = New-FakeWakeTask $true 'demand-args-0'
        $script:current.Definition.Actions.Count = 2
        $script:values = @{}
    }
    'wrong_settings_limit' {
        $script:current = New-FakeWakeTask $true 'demand-args-0'
        $script:current.Definition.Settings.ExecutionTimeLimit = 'PT72H'
        $script:values = @{}
    }
    'foreign_moved_wakehub_task' {
        $script:current = $null
        $script:subFolderTasks = @(New-FakeWakeTask $true 'demand-args-0')
        $script:values = @{}
    }
    'demand_pwsh77_direct_path' {
        $script:current = New-FakeWakeTask $true 'demand-args-0'
        $script:current.Definition.Actions.Entry.Path = $trustedPowerShellPaths[1]
        $script:values = @{}
    }
    'demand_untrusted_path' {
        $script:current = New-FakeWakeTask $true 'demand-args-0'
        $script:current.Definition.Actions.Entry.Path = 'C:\Untrusted\pythonw.exe'
        $script:values = @{}
    }
    'demand_workdir_mismatch' {
        $script:current = New-FakeWakeTask $true 'demand-args-0'
        $script:current.Definition.Actions.Entry.WorkingDirectory = 'C:\Temp'
        $script:values = @{}
    }
    'demand_args_mismatch' {
        $script:current = New-FakeWakeTask $true 'modified-demand-args'
        $script:values = @{}
    }
    'demand_pwsh_untrusted' {
        $script:current = New-FakeWakeTask $true 'demand-args-1'
        $script:values = @{}
    }
    'legacy_wrong_trigger_owner' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 $trustedPowerShellPaths[0] $trustedPowerShellDirs[0]
        $script:current.Definition.Triggers.Entry.UserId = 'S-1-5-21-999-999-999-1001'
        $script:values = @{}
    }
    'legacy_trigger_delay' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 $trustedPowerShellPaths[0] $trustedPowerShellDirs[0]
        $script:current.Definition.Triggers.Entry | Add-Member NoteProperty Delay 'PT10S'
        $script:values = @{}
    }
    'legacy_untrusted_exe' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' $historicalWorkDir
        $script:values = @{}
    }
    'legacy_pwsh77_args_mismatch' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 $trustedPowerShellPaths[1] $trustedPowerShellDirs[1]
        $script:current.Definition.Actions.Entry.Arguments = '-NoProfile -NonInteractive -Command "drifted"'
        $script:values = @{}
    }
    'legacy_pwsh77_workdir_mismatch' {
        $script:current = New-FakeWakeTask $false '' $true 3 0 $trustedPowerShellPaths[1] 'C:\Temp'
        $script:values = @{}
    }
    'd5_pwsh_unverified_unsigned' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[1] -argsOverride $pwshFileArgs
    }
    'd5_untrusted_exe_powershell51' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' -argsOverride $pwshFileArgs
    }
    'd5_pwsh_script_bad_custody' {
        $sec = [IO.FileSystemAclExtensions]::GetAccessControl([IO.FileInfo]::new($script:d5ScriptPath))
        $sec.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new('S-1-1-0'), 'Modify', 'Allow'))
        [IO.FileSystemAclExtensions]::SetAccessControl([IO.FileInfo]::new($script:d5ScriptPath), $sec)
    }
    'd5_pwsh_bad_flags' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] -argsOverride ('-UnknownFlag -File "' + $script:d5ScriptPath + '"')
    }
    'd5_disabled_contaminated_acl' {
        $badAcl = 'O:' + $sid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')(A;;GW;;;AU)'
        $script:d5 = New-FakeD5Task -enabled $false -state 1 -d5Sddl $badAcl
    }
    'd5_wrong_principal' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] -argsOverride $pwshFileArgs
        $script:d5.Definition.Principal.RunLevel = 1
    }
    'd5_wrong_trigger_pt1m' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] -argsOverride $pwshFileArgs
        $script:d5.Definition.Triggers.Entry.Repetition.Interval = 'PT1M'
    }
    'd5_disabled_active_instance' {
        $script:d5 = New-FakeD5Task -enabled $false -state 1 -instances 1
    }
    'd5_multiple_candidates' {
        $script:extraTasks = @(New-FakeD5Task -enabled $true -state 3 -taskName 'AI-Commerce-D5-CDP-Backup')
    }
    'd5_moved_subfolder' {
        $script:d5 = $null
        $script:subFolderTasks = @(New-FakeD5Task -enabled $true -state 3)
    }
    'd5_xml_contaminated' {
        $script:d5 = New-FakeD5Task -enabled $true -state 3 -exePath $trustedPowerShellPaths[0] -argsOverride $pwshFileArgs
        $script:d5.Xml = '<Task><Description>WakeHub-9444-Clean</Description></Task>'
    }
}

$registry = [pscustomobject]@{}
$registry | Add-Member ScriptMethod GetValueNames { $script:values.Keys }
$registry | Add-Member ScriptMethod GetValue { param($k) $script:values[$k] }
$registry | Add-Member ScriptMethod SetValue { $script:regWrites++; throw 'Never write registry' }
$registry | Add-Member ScriptMethod DeleteValue { $script:regWrites++; throw 'Never delete registry' }
$registry | Add-Member ScriptMethod Dispose {}

if ($case -like 'reset_*') {
    $script:values = @{ AutostartPending = 1 }
    $registry | Add-Member ScriptMethod GetValueKind { param($k) [Microsoft.Win32.RegistryValueKind]::DWord }
    $script:current.Xml = (New-LegacyRollbackXml -cmdPath $action.Path -cmdArgs $action.Arguments `
        -workDir $action.WorkingDirectory) -creplace '<Triggers>.*</Triggers>', '<Triggers />'
    $script:current.Sddl += '(A;;GW;;;AU)'
    $savedXml = $script:current.Xml
    $savedAcl = $script:current.Sddl
    if ($case -ceq 'reset_wrong_owner') { $savedAcl = $savedAcl.Replace('O:' + $sid, 'O:S-1-0-0') }
    if ($case -ceq 'reset_wrong_task') { $savedXml = $savedXml.Replace($name, 'OtherTask') }
    if ($case -ceq 'reset_acl_drift') { $savedAcl = $sddl }
    $image = ([ordered]@{ Xml = $savedXml; SecurityDescriptor = $savedAcl } | ConvertTo-Json -Compress)
    $script:resetValues = @{}
    if ($case -cnotin @('reset_absent', 'reset_empty')) {
        $script:resetValues.Backup = @{ WakeHub = $image; AutostartPending = ($case -cne 'reset_marker_drift') } |
            ConvertTo-Json -Compress
    }
    if ($case -cnotin @('reset_absent', 'reset_empty', 'reset_backup_only', 'reset_journal_changes')) {
        $script:resetValues.Complete = 1
    }
    if ($case -ceq 'reset_malformed') { $script:resetValues.Backup = '{"WakeHub":[],"AutostartPending":true}' }
    $resetJournal = [pscustomobject]@{ SubKeyCount = 0 }
    $resetJournal | Add-Member ScriptMethod GetValueNames { $script:resetValues.Keys }
    $resetJournal | Add-Member ScriptMethod GetValue { param($k) $script:resetValues[$k] }
    $resetJournal | Add-Member ScriptMethod GetValueKind {
        param($k)
        if ($k -ceq 'Backup') { return [Microsoft.Win32.RegistryValueKind]::String }
        return [Microsoft.Win32.RegistryValueKind]::DWord
    }
    $resetJournal | Add-Member ScriptMethod SetValue { $script:regWrites++; throw 'Never write reset journal' }
    $resetJournal | Add-Member ScriptMethod DeleteValue { $script:regWrites++; throw 'Never delete reset journal' }
    $resetJournal | Add-Member ScriptMethod Dispose {}
    $script:resetReads = 0
    $script:wakeReads = 0
}

$folder = [pscustomobject]@{ Path = '\' }
$folder | Add-Member ScriptMethod GetTask {
    param($taskName)
    if ($taskName -ceq 'AI-Commerce-D5-CDP-AtLogon') { return $script:d5 }
    if ($taskName -ceq $name) {
        if ($case -ceq 'reset_task_changes' -and (++$script:wakeReads) -eq 2) { $script:current.Sddl = $sddl }
        return $script:current
    }
    return $null
}
$folder | Add-Member ScriptMethod GetTasks {
    param($flags)
    $list = @()
    if ($script:current) { $list += $script:current }
    if ($script:d5) { $list += $script:d5 }
    $list += $script:extraTasks
    return ,$list
}
$subFolder = [pscustomobject]@{ Path = '\Other' }
$subFolder | Add-Member ScriptMethod GetTasks { param($flags) return ,$script:subFolderTasks }
$subFolder | Add-Member ScriptMethod GetFolders { param($flags) return ,@() }
$folder | Add-Member ScriptMethod GetFolders {
    param($flags)
    if ($script:subFolderTasks.Count) { return ,@($subFolder) }
    return ,@()
}
$folder | Add-Member ScriptMethod RegisterTaskDefinition { $script:writes++; throw 'Never mutate task' }
$folder | Add-Member ScriptMethod DeleteTask { $script:writes++; throw 'Never delete task' }
"""
        overrides = r"""
function Test-DemandRuntime { return $case -ne 'demand_runtime_unsigned' }
function Open-MigrationState($write) {
    if ($write) { $script:regWrites++; throw 'Must open read-only' }
    return $registry
}
$realSigned = (Get-Item function:Test-SignedExecutable).ScriptBlock
function Test-SignedExecutable($path, $publisher) {
    if ($path -ieq $chromePath -and $publisher -match 'Google') { return $true }
    if ($path -ieq $trustedPowerShellPaths[1] -and $publisher -match 'Microsoft') {
        return $case -notin @('d5_pwsh_unverified_unsigned', 'demand_pwsh_untrusted')
    }
    return & $realSigned $path $publisher
}
$realTrusted = (Get-Item function:Test-TrustedPowerShell).ScriptBlock
function Test-TrustedPowerShell($path) {
    if ($path -ieq $trustedPowerShellPaths[1]) {
        return ($case -notin @('d5_pwsh_unverified_unsigned', 'demand_pwsh_untrusted')) -and ($path -in $trustedPowerShellPaths)
    }
    return & $realTrusted $path
}
$realCustody = (Get-Item function:Get-AttestedPathCustodySddl).ScriptBlock
function Get-AttestedPathCustodySddl($path, $allowedOwners, $expectFile = $false) {
    if ($case -like 'd5_stale_*' -and !$expectFile -and
        $path -ieq [IO.Path]::GetDirectoryName($trustedPowerShellDirs[0])) { return 'test-install-custody' }
    $full = [IO.Path]::GetFullPath($path).TrimEnd([char]92)
    $rootPrefix = [IO.Path]::GetFullPath($script:d5RootDir).TrimEnd([char]92)
    if ($full -ieq $rootPrefix -or $full.StartsWith($rootPrefix + '\', [StringComparison]::OrdinalIgnoreCase)) {
        $parts = [Collections.Generic.Stack[string]]::new()
        for ($cur = $full; $cur; $cur = [IO.Path]::GetDirectoryName($cur)) {
            $parts.Push($cur)
            if ($cur -ieq $rootPrefix) { break }
        }
        $sections = [Security.AccessControl.AccessControlSections]::Owner -bor
            [Security.AccessControl.AccessControlSections]::Access
        $aceOwners = @($allowedOwners) + @('S-1-3-4')
        $leafSddl = $null
        foreach ($part in $parts) {
            $entry = Get-Item -LiteralPath $part -Force -ErrorAction Stop
            if (!$entry -or ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $null }
            $isLeaf = $part -ieq $full
            $aclObj = if ($isLeaf -and $expectFile) {
                [IO.FileSystemAclExtensions]::GetAccessControl([IO.FileInfo]$entry, $sections)
            } else {
                [IO.FileSystemAclExtensions]::GetAccessControl([IO.DirectoryInfo]$entry, $sections)
            }
            $partSddl = $aclObj.GetSecurityDescriptorSddlForm('Owner, Access')
            $sd = [Security.AccessControl.RawSecurityDescriptor]::new($partSddl)
            if (!$sd.Owner -or $sd.Owner.Value -cnotin $allowedOwners -or !$sd.DiscretionaryAcl) { return $null }
            foreach ($ace in $sd.DiscretionaryAcl) {
                if ($ace -isnot [Security.AccessControl.CommonAce]) { return $null }
                if ($ace.AceFlags -band [Security.AccessControl.AceFlags]::InheritOnly) { continue }
                if ($ace.AceType -eq [Security.AccessControl.AceType]::AccessDenied) { continue }
                if ($ace.AceType -ne [Security.AccessControl.AceType]::AccessAllowed) { return $null }
                if (($ace.AccessMask -band 0x500D0156) -and $ace.SecurityIdentifier.Value -cnotin $aceOwners) {
                    return $null
                }
            }
            if ($isLeaf) { $leafSddl = $partSddl }
        }
        return $leafSddl
    }
    return & $realCustody $path $allowedOwners $expectFile
}
"""
        functions = _after_task_registration(functions, overrides)
        if reset_probe:
            seam = "\n$receipt['journal'] +="
            functions = functions.replace(seam, r"""
function Open-ResetJournal {
    if ($case -ceq 'reset_absent') { return }
    if ($case -ceq 'reset_journal_changes' -and (++$script:resetReads) -eq 2) { $script:resetValues.Complete = 1 }
    return $resetJournal
}
""" + seam, 1)
        env = ca._child_environment()
        env.update(_offline_supervisor_pins())
        env.update(
            AI_COMMERCE_TASK_POWERSHELL=str(real_pwsh),
            AI_COMMERCE_TASK_TRUSTED_POWERSHELLS=specs,
            AI_COMMERCE_TASK_HISTORICAL_WORKDIR=str(historical_dir),
            TEST_HISTORICAL_WORKDIR=str(historical_dir),
            TEST_D5_SCRIPT_PATH=str(d5_script),
            TEST_D5_ROOT_DIR=str(d5_root),
        )
        forensic_backups = {
            "demand_ready_complete_d5_pwsh7_enabled": "VALID_BUT_UNBOUND",
            "demand_ready_rollback_only_partial": "VALID_BUT_UNBOUND",
            "demand_ready_fresh_d5_absent": "JOURNAL_ABSENT",
            "demand_ready_complete_only": "NO_TRUSTED_1270_CUSTODY",
            "forensic_invalid_complete_valid_rollback": "VALID_BUT_UNBOUND",
            "forensic_standalone_xml_in_journal": "NO_TRUSTED_1270_CUSTODY",
            "rollback_wrong_sddl_owner": "NO_TRUSTED_1270_CUSTODY",
            "rollback_wrong_sddl_acl": "NO_TRUSTED_1270_CUSTODY",
            "rollback_xml_dtd_xxe": "NO_TRUSTED_1270_CUSTODY",
            "multiple_wakehub_candidates": "VALID_BUT_UNBOUND",
            "wrong_acl_sddl": "JOURNAL_ABSENT",
            "unreadable_task_sddl": "JOURNAL_ABSENT",
            "malformed_task_sddl": "JOURNAL_ABSENT",
            "foreign_moved_wakehub_task": "JOURNAL_ABSENT",
            "d5_pwsh_unverified_unsigned": "VALID_BUT_UNBOUND",
            "d5_untrusted_exe_powershell51": "VALID_BUT_UNBOUND",
        }
        forensic_prefix = ""
        if case in forensic_backups:
            forensic_prefix = ca._CLEAN_9444_FORENSIC_READ_SCRIPT.removesuffix(ca._CLEAN_9444_TASK_RECONCILE_SCRIPT)
        harness_script = (
            forensic_prefix + f"$case = '{case}'\n" + _OFFLINE_SUPERVISOR_IDENTITY + fixture
            + "\n$outJson = & {\nfunction Read-Registration" + functions.replace("; exit", "; return")
            + "\n}\n"
            + "@{ out = ($outJson | ConvertFrom-Json); writes = $script:writes; regWrites = $script:regWrites;"
              " runCalls = $script:runCalls } | ConvertTo-Json -Compress -Depth 5\n"
        )
        stdin_runner = (
            "[Console]::InputEncoding=[Text.UTF8Encoding]::new(); "
            "& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))"
        )
        result = subprocess.run(
            [str(real_pwsh), *ca._CLEAN_POWERSHELL_FLAGS, stdin_runner],
            # The offline Windows harness exceeded 15 s under 12 MT-01 workers.
            input=harness_script, capture_output=True, text=True, encoding="utf-8", env=env, timeout=45,
        )
    finally:
        shutil.rmtree(raw_root, ignore_errors=True)
    assert result.returncode == 0 and not result.stderr, result.stderr
    observed = json.loads(result.stdout)
    expected = {"task": expected_task, "journal": expected_journal, "d5": expected_d5}
    if case in {"d5_stale_isolated", "d5_stale_disabled", "d5_stale_acl", "d5_stale_principal"}:
        expected["d5_isolation"] = "VERIFIED"
    if case in forensic_backups:
        expected["backup"] = forensic_backups[case]
    assert observed == {
        "out": expected,
        "writes": 0, "regWrites": 0, "runCalls": 0,
    }


_RESET_OFFLINE_CASES = (
    ("owned_acl_and_old_definition", "TASK_RESET_NOT_READY", None),
    ("already_ready", "TASK_RESET_ALREADY_READY", "TASK_RESET_ALREADY_READY"),
    ("already_ready_supervisor", "TASK_RESET_ALREADY_READY", "TASK_RESET_ALREADY_READY"),
    ("already_ready_pending", "UNKNOWN_EFFECT", "UNKNOWN_EFFECT"),
    ("historical_d5", "TASK_RESET_ALREADY_READY", "TASK_RESET_ALREADY_READY"),
    ("foreign_candidate", "AUTOSTART_CONFLICT", None),
    ("competing_action", "AUTOSTART_CONFLICT", None),
    ("supervisor_claim", "AUTOSTART_CONFLICT", None),
    ("supervisor_wrong_action", "AUTOSTART_CONFLICT", None),
    ("nested_alias", "AUTOSTART_CONFLICT", None),
    ("foreign_owner", "TASK_RESET_ALREADY_READY", None),
    ("missing_owner", "TASK_RESET_ALREADY_READY", None),
    ("malformed_descriptor", "TASK_RESET_ALREADY_READY", None),
    ("inaccessible_descriptor", "TASK_RESET_ALREADY_READY", None),
    ("wrong_folder", "AUTOSTART_CONFLICT", None),
    ("principal_alias", "TASK_RESET_ALREADY_READY", None),
    ("active_instance", "TASK_RESET_NOT_READY", None),
    ("missing_task", "TASK_RESET_NOT_READY", None),
    ("candidate_race", "AUTOSTART_CONFLICT", None),
    ("resume_mapped_acl", "TASK_RESET_ALREADY_READY", "TASK_RESET_ALREADY_READY"),
    ("resume_acl_mismatch", "TASK_RESET_ALREADY_READY", "TASK_RESET_ALREADY_READY"),
    ("resume_matching_image", "TASK_RESET_ALREADY_READY", "TASK_RESET_ALREADY_READY"),
    ("resume_prior_launcher", "TASK_RESET_ALREADY_READY", "TASK_RESET_ALREADY_READY"),
    *((case, "UNKNOWN_EFFECT", None) for case in (
        "resume_action_drift", "resume_malformed_backup", "resume_missing_backup",
        "resume_wrong_task", "resume_saved_without_marker", "resume_missing_marker", "resume_launch_pending",
        "resume_journal_race", "resume_task_race", "resume_marker_race", "resume_unrelated_migration",
        "resume_missing_task", "resume_active_task", "resume_foreign_candidate", "resume_after_retirement",
    )),
)


_RESET_OFFLINE_SCHEDULER = r"""
$ErrorActionPreference = 'Stop'
$env:PSModulePath = Join-Path $PSHOME 'Modules'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$session = [Diagnostics.Process]::GetCurrentProcess().SessionId
$sddl = 'O:' + $sid + 'D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;' + $sid + ')'
$name = 'AI-Commerce-WakeHub-9444-Clean-' + $sid
$d5Name = 'AI-Commerce-D5-CDP-AtLogon'
$foreignSid = 'S-1-5-21-101-202-303-987654'
$trustedPowerShellPaths = @($env:AI_COMMERCE_TASK_POWERSHELL)
$trustedPowerShellDirs = @([IO.Path]::GetDirectoryName($trustedPowerShellPaths[0]))
$action = [pscustomobject]@{
    Type = 0; Path = $env:TEST_RESET_PYTHONW; Arguments = 'offline-demand'
    WorkingDirectory = [IO.Path]::GetDirectoryName($env:TEST_RESET_PYTHONW)
}
$settings = [pscustomobject]@{
    AllowDemandStart = $true; AllowHardTerminate = $true; DisallowStartIfOnBatteries = $false
    Enabled = $true; ExecutionTimeLimit = 'PT45S'; Hidden = $false; MultipleInstances = 2
    RestartCount = 0; RestartInterval = $null; RunOnlyIfIdle = $false
    RunOnlyIfNetworkAvailable = $false; StartWhenAvailable = $false
    StopIfGoingOnBatteries = $false; WakeToRun = $false; DeleteExpiredTaskAfter = $null
}
function New-ResetDefinition($id, $path, $arguments, $workDir, $triggerCount, $interval) {
    $actions = [pscustomobject]@{
        Context = $id; Count = 1
        Entry = [pscustomobject]@{ Type = 0; Path = $path; Arguments = $arguments; WorkingDirectory = $workDir }
    }
    $actions | Add-Member ScriptMethod Item { param($i) if ($i -eq 1) { $this.Entry } }
    $triggers = [pscustomobject]@{
        Count = $triggerCount
        Entry = [pscustomobject]@{
            Type = 9; Enabled = $true; UserId = $sid
            Repetition = [pscustomobject]@{ Interval = $interval }
        }
    }
    $triggers | Add-Member ScriptMethod Item { param($i) if ($i -eq 1) { $this.Entry } }
    $definition = [pscustomobject]@{
        Principal = [pscustomobject]@{ Id = $id; UserId = $sid; LogonType = 3; RunLevel = 0; GroupId = $null }
        Settings = $settings.PSObject.Copy(); Actions = $actions; Triggers = $triggers
    }
    return $definition
}
function New-ResetTask($taskName, $definition) {
    $task = [pscustomobject]@{
        Name = $taskName; Path = '\' + $taskName; Definition = $definition
        Enabled = $true; State = 3; Sddl = $sddl; InstanceCount = 0
    }
    $task | Add-Member ScriptProperty Xml {
        $a = $this.Definition.Actions.Item(1)
        $t = $this.Definition.Triggers.Item(1)
        $escape = { param($text) [Security.SecurityElement]::Escape([string]$text) }
        '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><RegistrationInfo><URI>' +
            (& $escape $this.Path) + '</URI></RegistrationInfo><Principals><Principal><UserId>' +
            (& $escape $this.Definition.Principal.UserId) + '</UserId></Principal></Principals><Settings/>' +
            '<Actions><Exec><Command>' + (& $escape $a.Path) + '</Command><Arguments>' +
            (& $escape $a.Arguments) + '</Arguments></Exec></Actions><Triggers count="' +
            $this.Definition.Triggers.Count + '">' + (& $escape $t.Repetition.Interval) + '</Triggers></Task>'
    }
    $task | Add-Member ScriptMethod GetSecurityDescriptor {
        param($flags)
        if ($this.Name -ceq $name -and $case -eq 'inaccessible_descriptor') { throw 'Access denied' }
        $this.Sddl
    }
    $task | Add-Member ScriptMethod GetInstances { param($flags) [pscustomobject]@{ Count = $this.InstanceCount } }
    $task | Add-Member ScriptMethod Run { $script:runCalls++; throw 'Never run task during reset' }
    $task | Add-Member ScriptMethod RunEx { $script:runCalls++; throw 'Never run task during reset' }
    return $task
}

$expected = New-ResetDefinition 'WakeHubOwner' $action.Path $action.Arguments $action.WorkingDirectory 0 $null
$legacy = New-ResetDefinition 'WakeHubOwner' $trustedPowerShellPaths[0] 'legacy' $trustedPowerShellDirs[0] 1 'PT1M'
$script:wake = New-ResetTask $name $legacy
$script:protectedNames = @('AI-Commerce-EF02-01', 'AI-Commerce-HostOps-01')
$script:otherNames = $script:protectedNames
$aiRoot = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'AI-Commerce'
$d5Profile = Join-Path $aiRoot 'D5-Chrome-9333'
$chromePath = Join-Path $aiRoot 'StubChrome.exe'
$env:AI_COMMERCE_TASK_REGISTRY = 'OFFLINE-RESET-ONLY'
if ($case -like 'already_ready*' -or $case -cin @('historical_d5', 'foreign_owner', 'missing_owner',
        'malformed_descriptor', 'inaccessible_descriptor', 'principal_alias', 'candidate_race')) {
    $script:wake = New-ResetTask $name $expected
}
if ($case -eq 'already_ready_supervisor' -or $case -like 'supervisor_*') {
    $supervisorName = 'AI-Commerce-WakeHub-Supervisor'
    $supervisor = New-ResetTask $supervisorName (New-ResetDefinition 'WakeHubSupervisorOwner' '' '' '' 0 $null)
    Set-FakeSupervisorIdentity $supervisor
    $supervisor.State = 4
    $supervisor.InstanceCount = 1
    if ($case -eq 'supervisor_wrong_action') { $supervisor.Definition.Actions.Entry.Arguments += ' extra' }
    if ($case -eq 'supervisor_claim') {
        $supervisor | Add-Member -Force NoteProperty Xml '<Task>--remote-debugging-port=9444</Task>'
    }
}
if ($case -eq 'owned_acl_and_old_definition') {
    $script:wake.Sddl += '(A;;GA;;;' + $foreignSid + ')'
    $script:wake.Definition.Actions.Item(1).Arguments = 'obsolete action'
    $script:wake.Definition.Triggers.Item(1).Repetition.Interval = 'PT5M'
}
if ($case -eq 'foreign_candidate') { $script:otherNames += 'AI-Commerce-WakeHub-9444-Clean-' + $foreignSid }
if ($case -eq 'foreign_owner') { $script:wake.Sddl = $sddl.Replace(('O:' + $sid), ('O:' + $foreignSid)) }
if ($case -eq 'missing_owner') { $script:wake.Sddl = $sddl.Substring(2 + $sid.Length) }
if ($case -eq 'malformed_descriptor') { $script:wake.Sddl = 'invalid SDDL' }
if ($case -eq 'wrong_folder') { $script:wake.Path = '\Other\' + $name }
if ($case -eq 'principal_alias') { $script:wake.Definition.Principal.UserId = 'AzureAD\FixtureOwner' }
if ($case -eq 'active_instance') { $script:wake.InstanceCount = 1 }
if ($case -eq 'missing_task') { $script:wake = $null }
$d5Path = if ($case -eq 'historical_d5') {
    Join-Path ([IO.Path]::GetDirectoryName($trustedPowerShellDirs[0])) '7.4.99\pwsh.exe'
} else { $trustedPowerShellPaths[0] }
$d5Args = '-NoProfile -NonInteractive -Command "Start-Process -FilePath ''' + $chromePath +
    ''' -ArgumentList @(''--remote-debugging-port=9333'',''--remote-debugging-address=127.0.0.1'',''--user-data-dir=' +
    $d5Profile + ''',''--profile-directory=Default'')"'
$script:d5 = New-ResetTask $d5Name (New-ResetDefinition 'D5Owner' $d5Path $d5Args $null 1 $null)
$d5BeforeXml = $script:d5.Xml
$d5BeforeSddl = $script:d5.Sddl
$d5BeforeTriggers = $script:d5.Definition.Triggers | ConvertTo-Json -Depth 5 -Compress
$script:deletes = [Collections.Generic.List[string]]::new()
$script:registrations = [Collections.Generic.List[string]]::new()
$script:events = [Collections.Generic.List[string]]::new()
$script:runCalls = 0
$script:wakeReads = 0

$script:archive = [pscustomobject]@{ Path = '\Other\Archive' }
$script:archive | Add-Member ScriptMethod GetTasks {
    param($flags)
    if ($case -eq 'nested_alias') {
        return [pscustomobject]@{ Name = $name.ToUpperInvariant(); Path = $this.Path + '\' + $name }
    }
}
$script:archive | Add-Member ScriptMethod GetFolders { param($flags) return ,@() }
$script:otherFolder = [pscustomobject]@{ Path = '\Other' }
$script:otherFolder | Add-Member ScriptMethod GetTasks { param($flags) return ,@() }
$script:otherFolder | Add-Member ScriptMethod GetFolders { param($flags) $script:archive }
$folder = [pscustomobject]@{ Path = '\' }
$folder | Add-Member ScriptMethod GetTask {
    param($taskName)
    if ($taskName -ceq $name) {
        $script:events.Add('read:wake')
        if ((++$script:wakeReads) -eq 2) {
            if ($case -ceq 'resume_task_race') { $script:wake | Add-Member -Force NoteProperty Xml '<Task changed="true"/>' }
            if ($case -ceq 'candidate_race') { $script:otherNames += 'AI-Commerce-WakeHub-9444-Clean-' + $foreignSid }
            if ($case -ceq 'resume_marker_race') { $script:prior.Values.AutostartPending = 2 }
            if ($case -ceq 'resume_journal_race') { $script:resetJournal.Values.Backup += ' ' }
        }
        if (!$script:wake) { throw [Runtime.InteropServices.COMException]::new('Task absent', -2147024894) }
        return $script:wake
    }
    $script:events.Add('read:unexpected')
    throw 'Unexpected task lookup'
}
$folder | Add-Member ScriptMethod GetTasks {
    param($flags)
    $tasks = @($script:wake; $script:d5)
    if ($supervisor) { $tasks += $supervisor }
    $tasks += @($script:otherNames | ForEach-Object { [pscustomobject]@{ Name = $_; Xml = '<Task/>' } })
    if ($case -eq 'competing_action') {
        $tasks += [pscustomobject]@{ Name = 'AI-Commerce-Other'; Xml = '<Task>--remote-debugging-port=9444</Task>' }
    }
    return ,$tasks
}
$folder | Add-Member ScriptMethod GetFolders { param($flags) $script:otherFolder }
$folder | Add-Member ScriptMethod DeleteTask {
    $script:deletes.Add('unexpected'); throw 'Never delete a task during completion'
}
$folder | Add-Member ScriptMethod RegisterTaskDefinition {
    $script:registrations.Add('unexpected'); throw 'Never register a task during completion'
}

function New-FakeResetKey($values) {
    $key = [pscustomobject]@{ Values = $values; SubKeyCount = 0 }
    $key | Add-Member ScriptMethod GetValueNames { $this.Values.Keys }
    $key | Add-Member ScriptMethod GetValue { param($field) $this.Values[$field] }
    $key | Add-Member ScriptMethod GetValueKind {
        param($field)
        if ($this.Values[$field] -is [int]) { return [Microsoft.Win32.RegistryValueKind]::DWord }
        return [Microsoft.Win32.RegistryValueKind]::String
    }
    $key | Add-Member ScriptMethod SetValue {
        param($field, $value, $kind)
        $script:events.Add("write:$field")
        $this.Values[$field] = $value
    }
    $key | Add-Member ScriptMethod DeleteValue {
        param($field)
        if ($field -cne 'AutostartPending') { throw 'Historical journal is immutable' }
        $script:events.Add('retire:autostart')
        $this.Values.Remove($field)
    }
    $key | Add-Member ScriptMethod Flush {
        if (!$this.Values.ContainsKey('Backup')) {
            if ($case -ceq 'resume_after_retirement') { throw 'Injected error after marker removal' }
            return
        }
        if ($this.Values.ContainsKey('Complete')) { $script:events.Add('complete:flush'); return }
    }
    $key | Add-Member ScriptMethod Dispose {}
    return $key
}
$script:prior = New-FakeResetKey @{ DemandMigrationRollback = 'original #1270 journal'; DemandMigrationComplete = 1 }
if ($case -ceq 'already_ready_pending') { $script:prior.Values['AutostartPending'] = 1 }
$script:resetJournal = $null
$initialBackup = $null
if ($case -like 'resume_*') {
    $script:wake = New-ResetTask $name $expected
    if ($case -ceq 'resume_prior_launcher') {
        $script:wake.Definition = New-ResetDefinition 'WakeHubOwner' $action.Path `
            $env:AI_COMMERCE_TASK_PRIOR_ARGUMENTS $action.WorkingDirectory 0 $null
    }
    $savedTask = if ($case -ceq 'resume_matching_image') { $script:wake } else {
        New-ResetTask $name $legacy
    }
    $savedXml = $savedTask.Xml
    if ($case -ceq 'resume_wrong_task') { $savedXml = $savedXml.Replace($name, 'OtherTask') }
    $savedImage = [ordered]@{ Xml = $savedXml; SecurityDescriptor = $savedTask.Sddl } | ConvertTo-Json -Compress
    $initialBackup = @{ WakeHub = $savedImage; AutostartPending = ($case -cne 'resume_saved_without_marker') } |
        ConvertTo-Json -Compress
    if ($case -ceq 'resume_malformed_backup') { $initialBackup = '{"WakeHub":[],"AutostartPending":true}' }
    $script:resetJournal = New-FakeResetKey @{ Backup = $initialBackup }
    $script:prior = New-FakeResetKey @{ AutostartPending = 1 }
    switch ($case) {
        'resume_mapped_acl' { $script:wake.Sddl = 'O:' + $sid + 'D:P(A;;FA;;;BA)(A;;FA;;;' + $sid + ')(A;;FA;;;SY)' }
        'resume_acl_mismatch' { $script:wake.Sddl = $sddl.Replace('(A;;GA;;;BA)', '(A;;FR;;;BA)') }
        'resume_action_drift' {
            $script:wake.Definition = New-ResetDefinition 'WakeHubOwner' $action.Path 'drift' $action.WorkingDirectory 0 $null
        }
        'resume_missing_backup' { $script:resetJournal.Values.Remove('Backup'); $initialBackup = $null }
        'resume_missing_marker' { $script:prior.Values.Remove('AutostartPending') }
        'resume_launch_pending' { $script:prior.Values.LaunchPending = 1 }
        'resume_unrelated_migration' { $script:prior.Values.DemandMigrationComplete = 1 }
        'resume_active_task' { $script:wake.InstanceCount = 1 }
        'resume_missing_task' { $script:wake = $null }
        'resume_foreign_candidate' { $script:otherNames += 'AI-Commerce-WakeHub-9444-Clean-' + $foreignSid }
    }
}
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell reset with fake Task Scheduler")
@pytest.mark.parametrize("case, code, second", _RESET_OFFLINE_CASES)
def test_clean_9444_reset_offline(case, code, second):
    import sys

    real_pwsh = ca._trusted_powershells()[0]
    script = "\nfunction Read-Registration" + ca._CLEAN_9444_TASK_RESET.split("\nfunction Read-Registration", 1)[1]
    # Replace scheduler setup and HKCU access while exercising native completion checks.
    registry_seams = {
        '[Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($env:AI_COMMERCE_TASK_REGISTRY, $write)': '$script:prior',
        "[Microsoft.Win32.Registry]::CurrentUser.OpenSubKey(($env:AI_COMMERCE_TASK_REGISTRY + '-TaskReset'), $write)":
            '$script:resetJournal',
    }
    for original, fake in registry_seams.items():
        assert script.count(original) == 1
        script = script.replace(original, fake)
    assert "Registry]::CurrentUser" not in script
    # Keep inline and standalone exits inside $reset so the harness can emit its JSON receipt.
    script = re.sub(r"(?m)^([ \t]*)exit$", r"\1return", script.replace("; exit", "; return"))
    harness = (
        f"$case = '{case}'\n$retry = $" + str(second is not None).lower() + "\n"
        + _OFFLINE_SUPERVISOR_IDENTITY + _RESET_OFFLINE_SCHEDULER
        + "\n$reset = {\n" + script + "\n}\n"
        + r"""
$first = & $reset
$again = if ($retry) { & $reset }
$rawBackup = if ($script:resetJournal) { $script:resetJournal.GetValue('Backup') }
@{
    first = $first; again = $again; deletes = @($script:deletes)
    registrations = @($script:registrations); events = @($script:events)
    runCalls = $script:runCalls
    rollback = $script:prior.Values['DemandMigrationRollback']
    migrationComplete = $script:prior.Values['DemandMigrationComplete']
    autostartPending = $script:prior.Values.ContainsKey('AutostartPending')
    autostartValue = $script:prior.Values['AutostartPending']
    launchPending = $script:prior.Values.ContainsKey('LaunchPending')
    complete = if ($script:resetJournal) { $script:resetJournal.GetValue('Complete') }
    rawBackupPreserved = $rawBackup -ceq $initialBackup
    d5XmlPreserved = $script:d5.Xml -ceq $d5BeforeXml
    d5TriggerPreserved = ($script:d5.Definition.Triggers | ConvertTo-Json -Depth 5 -Compress) -ceq $d5BeforeTriggers
    d5AclPreserved = $script:d5.Sddl -ceq $d5BeforeSddl
    d5StatePreserved = $script:d5.Enabled -and $script:d5.State -eq 3 -and $script:d5.InstanceCount -eq 0
    otherNames = $script:otherNames
} | ConvertTo-Json -Compress -Depth 5
"""
    )
    env = ca._child_environment()
    env.update(_offline_supervisor_pins())
    env.update(AI_COMMERCE_TASK_POWERSHELL=str(real_pwsh),
               AI_COMMERCE_TASK_PRIOR_ARGUMENTS="offline-prior-demand",
               TEST_RESET_PYTHONW=str(Path(sys._base_executable).with_name("pythonw.exe")))
    stdin_runner = (
        "[Console]::InputEncoding=[Text.UTF8Encoding]::new(); "
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new(); "
        "& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))"
    )
    result = subprocess.run(
        [str(real_pwsh), *ca._CLEAN_POWERSHELL_FLAGS, stdin_runner],
        input=harness, capture_output=True, text=True, encoding="utf-8", env=env, timeout=45,
    )
    assert result.returncode == 0 and not result.stderr, result.stderr
    observed = json.loads(result.stdout)
    assert (observed["first"], observed["again"]) == (code, second), observed
    assert observed["deletes"] == observed["registrations"] == []
    assert observed["runCalls"] == 0
    assert {"AI-Commerce-EF02-01", "AI-Commerce-HostOps-01"} <= set(observed["otherNames"])
    assert all(observed[field] for field in ("d5XmlPreserved", "d5TriggerPreserved",
                                            "d5AclPreserved", "d5StatePreserved"))
    events = observed["events"]
    assert "read:unexpected" not in events
    if case.startswith("resume_"):
        completed = code == "TASK_RESET_ALREADY_READY"
        retired = completed or case == "resume_after_retirement"
        expected_writes = ["retire:autostart"] if retired else []
        if completed:
            expected_writes += ["write:Complete", "complete:flush"]
        assert [event for event in events if event != "read:wake"] == expected_writes
        assert observed["complete"] == (1 if completed else None)
        assert observed["rawBackupPreserved"] == (case != "resume_journal_race")
        assert observed["rollback"] is None
        assert observed["migrationComplete"] == (1 if case == "resume_unrelated_migration" else None)
        assert observed["launchPending"] == (case == "resume_launch_pending")
        marker = 2 if case == "resume_marker_race" else 1
        assert observed["autostartValue"] == (None if retired or case == "resume_missing_marker" else marker)
        return

    assert observed["rollback"] == "original #1270 journal"
    assert observed["migrationComplete"] == 1
    assert observed["launchPending"] is False
    assert observed["autostartPending"] == (case == "already_ready_pending")
    assert observed["complete"] is None and observed["rawBackupPreserved"]
    assert all(event == "read:wake" for event in events)


@pytest.mark.skipif(os.name != "nt", reason="Windows task inspection with fake Task Scheduler")
@pytest.mark.parametrize("case, read_code, start_code, runs", [
    ("current", "ALREADY_ENROLLED", "START_REQUESTED", 1),
    ("current-path-case", "ALREADY_ENROLLED", "START_REQUESTED", 1),
    ("prior", "AUTOSTART_CONFLICT", "AUTOSTART_CONFLICT", 0),
    ("current-to-prior", "ALREADY_ENROLLED", "AUTOSTART_CONFLICT", 0),
    ("prior-to-current", "AUTOSTART_CONFLICT", "AUTOSTART_CONFLICT", 0),
    ("port", "AUTOSTART_CONFLICT", "AUTOSTART_CONFLICT", 0),
    ("profile", "AUTOSTART_CONFLICT", "AUTOSTART_CONFLICT", 0),
    ("path", "AUTOSTART_CONFLICT", "AUTOSTART_CONFLICT", 0),
    ("workdir", "AUTOSTART_CONFLICT", "AUTOSTART_CONFLICT", 0),
    ("busy", "AUTOSTART_CONFLICT", "START_NOT_ATTEMPTED", 0),
    ("unsigned", "AUTOSTART_RUNTIME_UNAVAILABLE", "AUTOSTART_RUNTIME_UNAVAILABLE", 0),
    ("pending", "UNKNOWN_EFFECT", "START_NOT_ATTEMPTED", 0),
    ("incomplete-reset", "UNKNOWN_EFFECT", "START_NOT_ATTEMPTED", 0),
])
def test_clean_9444_current_action_required_at_read_and_runex(tmp_path, case, read_code, start_code, runs):
    shell = ca._trusted_powershells()[0]
    owner = tmp_path, 7, _OPERATOR_SID
    target = ca._ChromeTarget(tmp_path / "chrome.exe", tmp_path / "User Data", "Default", "http://127.0.0.1:9444", 9444)
    env = ca._clean_task_environment(owner, target, (target.executable,), shell)
    env.update(AI_COMMERCE_TASK_ATTEST_READY="1", TEST_RESET_PYTHONW=env["AI_COMMERCE_TASK_GUI"])

    def offline(native):
        script = "\nfunction Read-Registration" + native.split("\nfunction Read-Registration", 1)[1]
        script = _after_task_registration(script, selection)
        script = script.replace(
            '[Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($env:AI_COMMERCE_TASK_REGISTRY, $write)',
            '$script:prior',
        ).replace(
            "[Microsoft.Win32.Registry]::CurrentUser.OpenSubKey(($env:AI_COMMERCE_TASK_REGISTRY + '-TaskReset'), $write)",
            '$script:resetJournal',
        )
        assert "Registry]::CurrentUser" not in script
        return re.sub(r"(?m)^([ \t]*)exit$", r"\1return", script.replace("; exit", "; return"))

    selection = r"""
function Test-DemandRuntime { return $case -cne 'unsigned' }
if ($env:AI_COMMERCE_TASK_START_SESSION -and $case -cin @('current-to-prior', 'prior-to-current')) {
    $next = if ($case -ceq 'current-to-prior') { $env:AI_COMMERCE_TASK_PRIOR_ARGUMENTS }
        else { $action.Arguments }
    $script:wake = New-ResetTask $name (New-ResetDefinition 'WakeHubOwner' $action.Path $next $action.WorkingDirectory 0 $null)
    Set-FakeRunEx $script:wake
}
"""
    setup = r"""
function Set-FakeRunEx($task) {
    $task | Add-Member -Force ScriptMethod RunEx {
        param($runArguments, $flags, $requestedSession, $requestedSid)
        $script:runCalls++
        if ($null -ne $runArguments -or $flags -ne 12 -or $requestedSession -ne $session -or $requestedSid -cne $sid) {
            throw 'Unexpected RunEx arguments'
        }
        [pscustomobject]@{ InstanceGuid = 'synthetic-instance' }
    }
}
$action.Arguments = $env:AI_COMMERCE_TASK_ARGUMENTS
$actual = New-ResetDefinition 'WakeHubOwner' $action.Path $action.Arguments $action.WorkingDirectory 0 $null
$entry = $actual.Actions.Item(1)
switch -CaseSensitive ($case) {
    'current-path-case' {
        $entry.Path = $entry.Path.ToUpperInvariant()
        $entry.WorkingDirectory = $entry.WorkingDirectory.ToLowerInvariant()
    }
    { $_ -cin @('prior', 'prior-to-current') } { $entry.Arguments = $env:AI_COMMERCE_TASK_PRIOR_ARGUMENTS }
    'port' { $entry.Arguments = $entry.Arguments.Replace('--remote-debugging-port=9444', '--remote-debugging-port=9333') }
    'profile' { $entry.Arguments = $entry.Arguments.Replace('--profile-directory=Default', '--profile-directory=Other') }
    'path' { $entry.Path += '.other' }
    'workdir' { $entry.WorkingDirectory += '.other' }
}
$script:wake = New-ResetTask $name $actual
Set-FakeRunEx $script:wake
if ($case -ceq 'busy') { $script:wake.InstanceCount = 1 }
if ($case -ceq 'pending') { $script:prior.Values['LaunchPending'] = 1 }
if ($case -ceq 'incomplete-reset') { $script:resetJournal = New-FakeResetKey @{ Backup = 'historical' } }
"""
    harness = (
        f"$case = '{case}'\n" + _RESET_OFFLINE_SCHEDULER + setup
        + "\n$read = & {\n" + offline(ca._CLEAN_9444_TASK_READ_SCRIPT) + "\n}\n"
        + "$env:AI_COMMERCE_TASK_START_SESSION = [string]$session\n$start = & {\n"
        + offline(ca._CLEAN_9444_TASK_SCRIPT) + "\n}\n"
        + "@{ read = $read; start = $start; runs = $script:runCalls } | ConvertTo-Json -Compress\n"
    )
    result = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::InputEncoding=[Text.UTF8Encoding]::new(); "
         "& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))"],
        input=harness, text=True, encoding="utf-8", capture_output=True, timeout=25, env=env,
    )
    assert result.returncode == 0 and not result.stderr, result.stderr
    assert json.loads(result.stdout) == {"read": read_code, "start": start_code, "runs": runs}


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell launcher")
def test_clean_9444_launcher_profile_check_offline():
    checks = ca._CLEAN_9444_LAUNCHER.split("\nfunction Get-OwnerSid", 1)[0]
    command = "if ($PSVersionTable.PSVersion.Major -lt 7) { exit 7 }\n" + checks + r"""
$local = [Environment]::GetFolderPath('LocalApplicationData')
$root = Join-Path $local 'AI-Commerce'
$profileDir = Join-Path $root 'WakeHub-9444-Clean'
$defaultDir = Join-Path $profileDir 'Default'
function Get-Item($LiteralPath, [switch]$Force) {
    $script:pathsRead += $LiteralPath
    if ($case -eq 'junction' -and $LiteralPath -eq $root) {
        return [pscustomobject]@{ Attributes = [IO.FileAttributes]::ReparsePoint }
    }
    if ($LiteralPath -eq $defaultDir) {
        if ($case -eq 'missing') { throw 'private path' }
        if ($case -eq 'file') { return [IO.FileInfo]::new($LiteralPath) }
    }
    [IO.DirectoryInfo]::new($PSHOME)
}
function Get-ChildItem($LiteralPath, [switch]$Force) {
    if ($case -eq 'inaccessible' -and $LiteralPath -eq $defaultDir) { throw 'private denial' }
}
function Get-Acl { throw 'profile must use ordinary access' }
foreach ($case in @('accessible', 'missing', 'file', 'inaccessible', 'junction')) {
    $script:pathsRead = @()
    try { Assert-CleanProfile; 'ACCESSIBLE' }
    catch { $_.Exception.Message }
    if ($case -eq 'junction' -and $script:pathsRead[-1] -ne $root) { throw 'traversed junction' }
}
"""
    result = subprocess.run([str(ca._powershell()), *ca._CLEAN_POWERSHELL_FLAGS, command],
                            capture_output=True, text=True, encoding="ascii", timeout=15)
    assert result.returncode == 0 and not result.stderr
    assert result.stdout.splitlines() == ["ACCESSIBLE", *["PROFILE_UNAVAILABLE"] * 4]


_CLEAN_9444_OFFLINE_WINDOWS = r"""
$script:started = 0
$script:probed = 0
$script:pending = $case -eq 'pending'
$script:active = $case -in @('reuse', 'bad_cdp', 'wrong_session', 'wrong_owner',
    'wrong_profile', 'wrong_binary', 'duplicate', 'claimed', 'mixed')
$stub = [pscustomobject]@{}
$stub | Add-Member ScriptMethod Dispose {}
$stub | Add-Member ScriptMethod GetValueNames { if ($script:pending) { 'LaunchPending' } }
$stub | Add-Member ScriptMethod SetValue { $script:pending = $true }
$stub | Add-Member ScriptMethod DeleteValue { $script:pending = $false }
$stub | Add-Member ScriptMethod Flush {}
function Open-LauncherSlot {
    if ($case -eq 'busy') { throw 'SUPERVISOR_ACTIVE' }
    $stub
}
function Open-LaunchState($create) { $stub }
function Assert-InteractiveSession {
    if ($case -eq 'no_desktop') { throw 'WINDOWS_INTERACTIVE_REQUIRED' }
    7
}
function Assert-CleanProfile {
    if ($case -eq 'profile_unavailable') { throw 'PROFILE_UNAVAILABLE' }
}
function Assert-UnlockedProfile {
    if ($case -eq 'locked') { throw 'PROFILE_LOCKED' }
}
function Assert-SignedChrome($path) {
    if ($case -eq 'unsigned') { throw 'CHROME_EXECUTABLE_UNTRUSTED' }
}
function Get-OwnerSid($process) {
    if ($case -eq 'wrong_owner') { 'S-1-5-21-9-9-9-1001' } else { $sid }
}
function Test-PortListening { $script:active }
function Get-NetTCPConnection($State) {
    if ($script:active -and $case -ne 'claimed') {
        [pscustomobject]@{ LocalPort = 9444; LocalAddress = '127.0.0.1'; OwningProcess = 500 }
    }
    if ($case -eq 'foreign') {
        [pscustomobject]@{ LocalPort = 9444; LocalAddress = '127.0.0.1'; OwningProcess = 999 }
    }
    if ($case -eq 'mixed') {
        [pscustomobject]@{ LocalPort = 9444; LocalAddress = '::1'; OwningProcess = 500 }
    }
}
function Get-CimInstance($ClassName, $Filter, $OperationTimeoutSec) {
    [pscustomobject]@{ ProcessId = 401; CommandLine = 'chrome.exe' }
    [pscustomobject]@{ ProcessId = 402; CommandLine = 'chrome.exe --type=renderer --remote-debugging-port=0' }
    if ($extraCommand) { [pscustomobject]@{ ProcessId = 404; CommandLine = $extraCommand } }
    if ($case -eq 'child_port_claim' -or ($case -eq 'late_child_port_claim' -and $script:pending)) {
        [pscustomobject]@{ ProcessId = 403; CommandLine = 'chrome.exe --type=renderer --remote-debugging-port=9444' }
    }
    if (!$script:active) { return }
    $command = [string][char]34 + $executables[0] + [char]34 + ' ' + $chromeArguments
    if ($case -eq 'reuse') {
        $command = 'chrome.exe --user-data-dir=' + [char]34 + $profileDir + [char]34 + ' --remote-debugging-port=9444'
    }
    if ($case -eq 'wrong_profile') { $command = $command.Replace('--profile-directory=Default', '--profile-directory=Other') }
    $ownerSession = if ($case -eq 'wrong_session') { 8 } else { 7 }
    $path = if ($case -eq 'wrong_binary') { 'C:\Unowned\chrome.exe' } else { $executables[0] }
    [pscustomobject]@{ ProcessId = 500; ExecutablePath = $path; SessionId = $ownerSession
        CreationDate = [DateTime]'2026-11-18T01:00:00Z'; CommandLine = $command }
    if ($case -eq 'reuse') {
        [pscustomobject]@{ ProcessId = 501; ExecutablePath = $executables[0]; SessionId = 7
            CreationDate = [DateTime]'2026-11-18T01:00:00Z'; CommandLine = $command + ' --type=renderer' }
    }
    if ($case -eq 'duplicate') {
        [pscustomobject]@{ ProcessId = 502; ExecutablePath = $executables[0]; SessionId = 7
            CreationDate = [DateTime]'2026-11-18T01:00:00Z'; CommandLine = $command }
    }
}
function Start-CleanChrome {
    if (!$script:pending) { throw 'fixture: launched before durable reservation' }
    $script:started++
    if ($case -eq 'failed_spawn') { throw 'private native detail' }
    $script:active = $true
    $pidSeen = if ($case -eq 'different_pid') { 501 } else { 500 }
    [pscustomobject]@{ Id = $pidSeen; HasExited = $false }
}
function Read-DevToolsVersion($milliseconds) {
    $script:probed++
    $hostName = if ($case -in @('bad_cdp', 'bad_start_cdp')) { 'example.invalid' } else { '127.0.0.1' }
    [pscustomobject]@{ Browser = 'Chrome/123'; 'Protocol-Version' = '1.3'
        webSocketDebuggerUrl = 'ws://' + $hostName + ':9444/devtools/browser/test' }
}
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell launcher")
@pytest.mark.parametrize("case, code, starts, probes, pending", [
    ("start", "STARTED", 1, 1, False),
    ("reuse", "REUSE", 0, 1, False),
    ("foreign", "FOREIGN_PORT_OWNER", 0, 0, False),
    ("wrong_session", "BROWSER_OWNERSHIP_UNPROVEN", 0, 0, False),
    ("wrong_owner", "BROWSER_OWNERSHIP_UNPROVEN", 0, 0, False),
    ("wrong_profile", "BROWSER_OWNERSHIP_UNPROVEN", 0, 0, False),
    ("wrong_binary", "BROWSER_OWNERSHIP_UNPROVEN", 0, 0, False),
    ("mixed", "BROWSER_OWNERSHIP_UNPROVEN", 0, 0, False),
    ("duplicate", "BROWSER_OWNERSHIP_UNPROVEN", 0, 0, False),
    ("claimed", "PROFILE_ALREADY_ACTIVE_NO_CDP", 0, 0, False),
    ("child_port_claim", "FOREIGN_PORT_OWNER", 0, 0, False),
    ("late_child_port_claim", "UNKNOWN_EFFECT", 0, 0, True),
    ("locked", "PROFILE_LOCKED", 0, 0, False),
    ("profile_unavailable", "PROFILE_UNAVAILABLE", 0, 0, False),
    ("unsigned", "CHROME_EXECUTABLE_UNTRUSTED", 0, 0, False),
    ("no_desktop", "WINDOWS_INTERACTIVE_REQUIRED", 0, 0, False),
    ("busy", "SUPERVISOR_ACTIVE", 0, 0, False),
    ("bad_cdp", "CDP_PROTOCOL_UNAVAILABLE", 0, 1, False),
    ("pending", "UNKNOWN_EFFECT", 0, 0, True),
    ("failed_spawn", "UNKNOWN_EFFECT", 1, 0, True),
    ("bad_start_cdp", "UNKNOWN_EFFECT", 1, 1, True),
    ("different_pid", "UNKNOWN_EFFECT", 1, 0, True),
])
def test_clean_9444_inline_launcher_offline(tmp_path, case, code, starts, probes, pending):
    local = tmp_path / "Owner's Local App Data"
    owner = (local, 7, _OPERATOR_SID)
    target = ca._ChromeTarget(
        tmp_path / "Program Files" / "chrome.exe", local / "AI-Commerce" / ca._CLEAN_9444_PROFILE,
        "Default", "http://127.0.0.1:9444", 9444)
    launcher = ca._clean_launcher(owner, target, (target.executable,))
    native_boundary = "\n$slot = $null"
    assert launcher.count(native_boundary) == 1
    launcher = launcher.replace(native_boundary, _CLEAN_9444_OFFLINE_WINDOWS + native_boundary)
    command = (
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new()\n"
        f"$case = '{case}'\n"
        f"$result = {launcher}\n"
        "@{ code = $result; starts = $script:started; probes = $script:probed;"
        " pending = $script:pending } | ConvertTo-Json -Compress\n"
    )
    result = subprocess.run([str(ca._powershell()), *ca._CLEAN_POWERSHELL_FLAGS, command],
                            capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0 and not result.stderr
    assert json.loads(result.stdout) == {"code": code, "starts": starts, "probes": probes, "pending": pending}


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell launcher")
@pytest.mark.parametrize("case, claim, code", [
    ("start", "--remote-debugging-port=9222", "STARTED"),
    ("reuse", "", "REUSE"),
    ("foreign", "", "FOREIGN_PORT_OWNER"),
    ("start", "--user-data-dir=\"{profile}\" --remote-debugging-port=9222", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("start", "-remote-debugging-port=9444", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("start", "/user-data-dir=\"{profile}\"", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("start", '"--REMOTE-DEBUGGING-PORT=9444"', "BROWSER_OWNERSHIP_UNPROVEN"),
    ("start", '--remote-"debugging"-port=9444', "FOREIGN_PORT_OWNER"),
    ("start", '--remote-debugging-port "9444"', "BROWSER_OWNERSHIP_UNPROVEN"),
    ("start", '--remote-debugging-port=" "', "BROWSER_OWNERSHIP_UNPROVEN"),
    ("start", '--remote-"debugging-port=9444', "BROWSER_OWNERSHIP_UNPROVEN"),
    ("start", "--remote-debugging-port=bad", "BROWSER_OWNERSHIP_UNPROVEN"),
    ("late_child_port_claim", "", "UNKNOWN_EFFECT"),
    ("command_unavailable", "", "PROJECT_LAUNCHER_COMMAND_UNAVAILABLE"),
])
def test_configured_9444_launcher_checks_claims_offline(tmp_path, case, claim, code):
    shell = shutil.which("pwsh")
    if not shell:
        pytest.skip("PowerShell 7 required")
    owner = (tmp_path / "Local App Data", 7, _OPERATOR_SID)
    target = ca._ConfiguredDemandTarget(
        tmp_path / "Program Files" / "chrome.exe", owner[0] / "Configured Profile",
        "Default", "http://127.0.0.1:9444", 9444, owner[0] / "AI-Commerce" / "project.json", "a" * 64,
    )
    launcher = ca._clean_launcher(owner, target, (target.executable,))
    # Route only the synthetic census through its stubs. The separate pythonw
    # fixture checks actual module-qualified command discovery.
    for command in ca._PROJECT_LAUNCHER_COMMANDS[:2]:
        _, name = command.split("\\", 1)
        launcher = launcher.replace(f"({command} ", f"({name} ")
    preflight = r"""
function Get-Command($CommandType, $ErrorAction, $Name) {
    if ($case -eq 'command_unavailable' -or @($Name).Count -ne 5) { throw 'not available' }
}
"""
    boundary = "\n$slot = $null"
    assert launcher.count(boundary) == 1
    launcher = launcher.replace(boundary, _CLEAN_9444_OFFLINE_WINDOWS + preflight + boundary)
    claim = ("chrome.exe " + claim.format(profile=target.user_data_dir)).replace("'", "''") if claim else ""
    command = (
        f"$case = '{case}'\n$extraCommand = '{claim}'\n"
        f"$result = {launcher}\n"
        "@{ code = $result; starts = $script:started; probes = $script:probed;"
        " pending = $script:pending } | ConvertTo-Json -Compress\n"
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command",
         "[Console]::InputEncoding=[Text.UTF8Encoding]::new(); "
         "& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))"],
        input=command, text=True, encoding="utf-8", capture_output=True, timeout=15,
    )
    assert result.returncode == 0 and not result.stderr, result.stderr
    assert json.loads(result.stdout) == {
        "code": code, "starts": int(code == "STARTED"), "probes": int(code in {"STARTED", "REUSE"}),
        "pending": case == "late_child_port_claim",
    }


def test_clean_9444_cli_refuses_caller_selected_native_inputs(clean_9444, capsys, monkeypatch):
    assert ca.main(["ensure-clean-9444"]) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "OPT_IN_REQUIRED"
    monkeypatch.setitem(ca.os.environ, "CI", "true")
    assert ca.main(["ensure-clean-9444", "--opt-in"]) == 2
    output = capsys.readouterr()
    assert json.loads(output.out) == {"status": "HOLD", "code": "LOCAL_OPERATOR_ONLY"}
    assert output.err == ""
    for option in ("--config", "--checkout", "--port", "--executable", "--url", "--command"):
        with pytest.raises(SystemExit) as exit_info:
            ca.main(["install-clean-9444-autostart", "--opt-in", option, "untrusted"])
        assert exit_info.value.code == 2


def test_clean_9444_import_is_inert(monkeypatch):
    import runpy
    import sys

    def unexpected(*args, **kwargs):
        pytest.fail("Import triggered a native effect")

    monkeypatch.setitem(sys.modules, "winreg", None)
    monkeypatch.setattr(ca.subprocess, "Popen", unexpected)
    monkeypatch.setattr(ca.subprocess, "run", unexpected)
    loaded = runpy.run_path(ca.__file__)
    assert callable(loaded["install_clean_9444_autostart"])


@pytest.mark.parametrize("fault", [
    "sid", "session", "creation", "executable", "argv0", "profile", "data_dir", "address",
    "foreign_listener", "duplicate_listener", "duplicate_pid", "competing_port", "competing_profile",
    "foreign_helper", "unknown_candidate", "duplicate_switch", "aliased_switch", "unsafe_flag",
    "remote_origins", "navigation_arg",
])
def test_owned_9444_adoption_rejects_unproven_identity(monkeypatch, tmp_path, fault):
    env, _, _, inventory, _ = logon_fixture(monkeypatch, tmp_path, running=True)
    target, = inventory["processes"]
    listener, = inventory["listeners"]
    argv = env.command()
    metadata = {
        "sid": ("OwnerSid", "S-1-5-18"), "session": ("SessionId", 2),
        "creation": ("CreationDate", "invalid"), "executable": ("ExecutablePath", "other.exe"),
    }
    substitutions = {
        "argv0": (0, "chrome.exe"), "profile": (2, "--profile-directory=Other"),
        "data_dir": (1, f"--user-data-dir={tmp_path}"),
        "address": (3, "--remote-debugging-address=0.0.0.0"),
    }
    extras = {
        "duplicate_switch": "--remote-debugging-port=9444", "aliased_switch": "/profile-directory=Other",
        "unsafe_flag": "--no-sandbox", "remote_origins": "--remote-allow-origins=*",
        "navigation_arg": "https://example.invalid/",
    }
    if fault in metadata:
        key, value = metadata[fault]
        target[key] = value
    elif fault in substitutions:
        index, arg = substitutions[fault]
        argv[index] = arg
    elif fault in extras:
        argv.append(extras[fault])
    elif fault == "foreign_listener":
        listener["OwningProcess"] += 1
    elif fault == "duplicate_listener":
        inventory["listeners"].append(dict(listener))
    else:
        competitor_args = {
            "duplicate_pid": [str(env.executable)],
            "competing_port": [str(env.executable), "--remote-debugging-port=09444"],
            "competing_profile": [str(env.executable), f"--user-data-dir={env.user_data_dir}"],
            "foreign_helper": [str(env.executable), "--type=renderer", f"--user-data-dir={env.user_data_dir}"],
        }
        args = competitor_args.get(fault)
        target_pid = target["ProcessId"]
        inventory["processes"].append(dict(
            target, ProcessId=target_pid if fault == "duplicate_pid" else target_pid + 1,
            CommandLine=json.dumps(args) if args else None, OwnerSid="S-1-5-18",
        ))
    target["CommandLine"] = json.dumps(argv)
    with pytest.raises(ca.AcquisitionBlocked, match="^BROWSER_OWNERSHIP_UNPROVEN$"):
        ca._observe_9444_inventory(env, inventory, session=1, sid=_OPERATOR_SID)


@pytest.mark.parametrize("fault", [
    "listener", "port", "session", "creation", "executable", "argv0",
    "--type", "--type=", "--type= ", "--type=utility", "/type=utility", "-type=utility",
    "--profile-directory=Other", "/profile-directory=Default", "--remote-debugging-address=0.0.0.0",
    "positional_type",
])
def test_owned_9444_rejects_contradictory_profile_helper(monkeypatch, tmp_path, fault):
    env, _, _, inventory, _ = logon_fixture(monkeypatch, tmp_path, running=True)
    target, = inventory["processes"]
    helper = dict(target, ProcessId=target["ProcessId"] + 1)
    args = [str(env.executable), f"--user-data-dir={env.user_data_dir}", "--type=crashpad-handler"]
    if fault == "listener":
        target["CommandLine"] = json.dumps([str(env.executable)])
        args = env.command() + ["--type=crashpad-handler"]
        inventory["listeners"][0]["OwningProcess"] = helper["ProcessId"]
    elif fault == "port":
        args.append("--remote-debugging-port=9444")
    elif fault == "session":
        helper["SessionId"] = 2
    elif fault == "creation":
        helper["CreationDate"] = "invalid"
    elif fault == "executable":
        helper["ExecutablePath"] = "other.exe"
    elif fault == "argv0":
        args[0] = "other.exe"
    elif fault == "positional_type":
        args.insert(-1, "--")
    elif fault in ("--type", "--type=", "--type= "):
        args[-1] = fault
    else:
        args.append(fault)
    helper["CommandLine"] = json.dumps(args)
    inventory["processes"].append(helper)
    with pytest.raises(ca.AcquisitionBlocked, match="^BROWSER_OWNERSHIP_UNPROVEN$"):
        ca._observe_9444_inventory(env, inventory, session=1, sid=_OPERATOR_SID)


@pytest.mark.parametrize("fault", [None, "missing_parent", "cycle", "reused_parent", "foreign_parent",
                                  "foreign_child", "other_root", "wrong_profile", "wrong_port", "listener"])
def test_9444_inherited_profile_and_port_require_exact_listener_ancestry(monkeypatch, tmp_path, fault):
    env, _, _, inventory, _ = logon_fixture(monkeypatch, tmp_path, running=True)
    root, = inventory["processes"]
    pid = root["ProcessId"]
    parent = dict(root, ProcessId=pid + 1, ParentProcessId=pid, CreationDate="2026-11-14T01:00:01Z",
                  CommandLine=json.dumps([str(env.executable), "--type=future-helper"]))
    args = env.command() + ["--type=future-child"]
    child = dict(root, ProcessId=pid + 2, ParentProcessId=pid + 1, CreationDate="2026-11-14T01:00:02Z")
    if fault == "missing_parent":
        del child["ParentProcessId"]
    elif fault == "cycle":
        parent["ParentProcessId"] = pid + 2
    elif fault == "reused_parent":
        parent["CreationDate"] = "2026-11-14T01:00:03Z"
    elif fault == "foreign_parent":
        parent["OwnerSid"] = "S-1-5-18"
    elif fault == "foreign_child":
        child["SessionId"] = 2
    elif fault == "other_root":
        parent["CommandLine"] = json.dumps([str(env.executable)])
    elif fault == "wrong_profile":
        args[2] = "--profile-directory=Other"
    elif fault == "wrong_port":
        args[4] = "--remote-debugging-port=9443"
    elif fault == "listener":
        inventory["listeners"].append(dict(inventory["listeners"][0], OwningProcess=pid + 2))
    child["CommandLine"] = json.dumps(args)
    inventory["processes"] += [child, parent]  # Neither traversal nor proof depends on CIM row order.
    for observe in (ca._legacy_health_inventory, ca._observe_9444_inventory, ca._lifecycle_inventory):
        if fault:
            hold = ca._Lifecycle9444Hold if observe is ca._lifecycle_inventory else ca.AcquisitionBlocked
            with pytest.raises(hold, match="^BROWSER_OWNERSHIP_UNPROVEN$"):
                observe(env, inventory, session=1, sid=_OPERATOR_SID)
        else:
            state, identity = observe(env, inventory, session=1, sid=_OPERATOR_SID)
            assert state == "OWNED" and tuple(row[0] for row in identity[1]) == (pid,)
    inventory["listeners"] = []
    with pytest.raises(ca.AcquisitionBlocked, match="^PROFILE_ALREADY_ACTIVE_NO_CDP$"):
        ca._legacy_health_inventory(env, inventory, session=1, sid=_OPERATOR_SID)


def test_9444_lifecycle_distinguishes_target_from_ordinary_chrome(monkeypatch, tmp_path):
    env, _, _, _, _ = logon_fixture(monkeypatch, tmp_path, allow_launch=True, running=False)
    sid = _OPERATOR_SID
    ordinary_browser = {
        "ProcessId": 401,
        "ExecutablePath": str(env.executable),
        "CommandLine": json.dumps([str(env.executable)]),
        "SessionId": 1,
        "OwnerSid": sid,
        "CreationDate": "2026-11-05T01:00:00Z",
    }
    ordinary_child = {
        "ProcessId": 402,
        "ExecutablePath": str(env.executable),
        "CommandLine": json.dumps([str(env.executable), "--type=renderer", "--remote-debugging-port=0"]),
        "SessionId": 1,
        "OwnerSid": sid,
        "CreationDate": "2026-11-05T01:00:01Z",
    }

    for processes in ([], [ordinary_child], [ordinary_browser, ordinary_child]):
        absent = {"listeners": [], "processes": processes}
        assert ca.evaluate(env, absent, session_id=1, expected_sid=sid, parse=ca._commandline_argv) == ("ABSENT", None)
        for observe in (ca._lifecycle_inventory, ca._legacy_health_inventory):
            assert observe(env, absent, session=1, sid=sid) == ("ABSENT", ((), ()))

    owned_proc = {
        "ProcessId": 500,
        "ExecutablePath": str(env.executable),
        "CommandLine": json.dumps(env.command()),
        "SessionId": 1,
        "OwnerSid": sid,
        "CreationDate": "2026-11-05T01:00:02Z",
    }
    target_helpers = [
        dict(owned_proc, ProcessId=pid, CommandLine=json.dumps([
            str(env.executable), f"--user-data-dir={env.user_data_dir}", f"--type={kind}",
        ]))
        for pid, kind in ((501, "crashpad-handler"), (502, "future-helper"))
    ]
    inv_mixed_owned = {
        "listeners": [{"LocalAddress": "127.0.0.1", "LocalPort": 9444, "OwningProcess": 500}],
        "processes": [ordinary_browser, ordinary_child, owned_proc, *target_helpers],
    }
    state, identity = ca._legacy_health_inventory(env, inv_mixed_owned, session=1, sid=sid)
    assert state == "OWNED" and identity[0] == (("127.0.0.1", 9444, 500),) and len(identity[1]) == 1 and identity[1][0][0] == 500
    assert ca._lifecycle_inventory(env, inv_mixed_owned, session=1, sid=sid) == (state, identity)
    starting = dict(inv_mixed_owned, listeners=[])
    assert ca._lifecycle_inventory(env, starting, session=1, sid=sid) == ("NO_LISTENER", ((), identity[1]))
    with pytest.raises(ca.AcquisitionBlocked, match="^PROFILE_ALREADY_ACTIVE_NO_CDP$"):
        ca.evaluate(env, starting, session_id=1, expected_sid=sid, parse=ca._commandline_argv)

    owned_proc["CommandLine"] = json.dumps(env.command() + ["--enable-logging"])
    assert ca._legacy_health_inventory(env, inv_mixed_owned, session=1, sid=sid)[0] == "OWNED"
    with pytest.raises(ca.AcquisitionBlocked, match="^BROWSER_OWNERSHIP_UNPROVEN$"):
        ca._observe_9444_inventory(env, inv_mixed_owned, session=1, sid=sid)
    for inventory in (inv_mixed_owned, starting):
        with pytest.raises(ca._Lifecycle9444Hold, match="^PROCESS_IDENTITY_UNKNOWN$"):
            ca._lifecycle_inventory(env, inventory, session=1, sid=sid)
    owned_proc["CommandLine"] = json.dumps(env.command())

    # Fail-closed negatives: foreign listener, non-loopback listener, wrong port, missing/unparseable
    # CommandLine, helper claiming dedicated profile, and foreign 9444 claimant without listener.
    negatives = [
        ({"listeners": [{"LocalAddress": "0.0.0.0", "LocalPort": 9444, "OwningProcess": 500}], "processes": [owned_proc]},
         "CDP_NOT_LOOPBACK_OWNED"),
        ({"listeners": [{"LocalAddress": "127.0.0.1", "LocalPort": 9333, "OwningProcess": 500}], "processes": [owned_proc]},
         "WINDOWS_PROBE_INVALID"),
        ({"listeners": [{"LocalAddress": "127.0.0.1", "LocalPort": 9444, "OwningProcess": 999}], "processes": [ordinary_browser]},
         "BROWSER_OWNERSHIP_UNPROVEN"),
        ({"listeners": [], "processes": [{**ordinary_browser, "CommandLine": ""}]},
         "BROWSER_OWNERSHIP_UNPROVEN"),
        ({"listeners": [], "processes": [{**ordinary_child, "CommandLine": json.dumps([str(env.executable), "--type=renderer", f"--user-data-dir={env.user_data_dir}"])}]},
         "PROFILE_ALREADY_ACTIVE_NO_CDP"),
        ({"listeners": [], "processes": [{**ordinary_browser, "CommandLine": json.dumps([str(env.executable), "--remote-debugging-port=9444"])}]},
         "BROWSER_OWNERSHIP_UNPROVEN"),
        ({"listeners": None, "processes": []}, "WINDOWS_PROBE_INVALID"),
    ]
    for bad_inventory, expected_code in negatives:
        with pytest.raises(ca.AcquisitionBlocked, match=f"^{expected_code}$"):
            ca._legacy_health_inventory(env, bad_inventory, session=1, sid=sid)
        with pytest.raises(ca._Lifecycle9444Hold):
            ca._lifecycle_inventory(env, bad_inventory, session=1, sid=sid)
    for competing in (dict(owned_proc, ProcessId=501), dict(
            ordinary_browser, CommandLine=json.dumps([str(env.executable), "--remote-debugging-port=9444"]))):
        for listeners in ([], inv_mixed_owned["listeners"]):
            bad_inventory = {"listeners": listeners, "processes": [owned_proc, competing]}
            with pytest.raises(ca._Lifecycle9444Hold, match="^BROWSER_OWNERSHIP_UNPROVEN$"):
                ca._lifecycle_inventory(env, bad_inventory, session=1, sid=sid)


def test_prefer_installed_powershell_does_not_require_clean_task(monkeypatch, tmp_path):
    stable = tmp_path / "PowerShell" / "7" / "pwsh.exe"
    preview = tmp_path / "PowerShell" / "7.7" / "pwsh.exe"
    clean_calls = []

    def failing_clean_task_pwsh(bootstrap):
        clean_calls.append(bootstrap)
        raise ca.AcquisitionBlocked("POWERSHELL_UNAVAILABLE")

    monkeypatch.setattr(ca, "_trusted_powershells", lambda: (stable, preview))
    monkeypatch.setattr(ca, "_clean_task_powershell", failing_clean_task_pwsh)
    with pytest.raises(ca.AcquisitionBlocked, match="^POWERSHELL_UNAVAILABLE$"):
        ca._powershell()
    assert clean_calls == [stable]
    with ca._prefer_installed_powershell():
        assert ca._powershell() == stable
    assert clean_calls == [stable]

