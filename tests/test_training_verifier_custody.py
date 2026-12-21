import hashlib
import os

import pytest

from ai_commerce.learning import training_verifier_custody as m


@pytest.mark.parametrize("case", ["valid", "hardlink", "wrong-bytes", "wrong-path"])
def test_exact_system_verifier_is_held(tmp_path, monkeypatch, case):
    root = tmp_path / "System32"
    (root / "OpenSSH").mkdir(parents=True)
    exe = root / "OpenSSH" / "ssh-keygen.exe"
    exe.write_bytes(b"fixture only")
    if case == "hardlink":
        os.link(exe, root / "system-servicing-alias")
    events = []
    monkeypatch.setattr(m, "_windows_system_directory", lambda: root)

    def open_handle(path, flags, **kw):
        assert flags == os.O_RDONLY
        events.append(("opened", path, kw))
        return path, lambda p: events.append(("closed", p))

    monkeypatch.setattr(m, "_windows_handle", open_handle)
    monkeypatch.setattr(m, "_read_handle", lambda p, _: p.open("rb"))
    pin = hashlib.sha256(exe.read_bytes()).hexdigest()
    scope = m.windows_training_verifier_custody(exe if case != "wrong-path" else exe.with_name("other"),
                                                pin if case != "wrong-bytes" else "0" * 64)
    if case in ("valid", "hardlink"):
        with scope as pinned:
            assert pinned == exe
            assert events[-1] == ("opened", exe, {"read_only_share": True})
            assert all(event[0] == "opened" for event in events)
        assert events[-1] == ("closed", exe.parents[-1])
    else:
        with pytest.raises(ValueError, match="CUSTODY_UNVERIFIED"), scope:
            pytest.fail("invalid verifier admitted")
        if case == "wrong-path":
            assert events == []


@pytest.mark.skipif(os.name != "nt", reason="requires Win32 file-sharing semantics")
def test_real_share_denies_alias_writer_and_replace_in_fixture(tmp_path, monkeypatch):
    root = tmp_path / "System32"
    (root / "OpenSSH").mkdir(parents=True)
    exe = root / "OpenSSH" / "ssh-keygen.exe"
    exe.write_bytes(b"fixture, never executed")
    alias = root / "system-servicing-alias"
    os.link(exe, alias)
    pin = hashlib.sha256(exe.read_bytes()).hexdigest()
    monkeypatch.setattr(m, "_windows_system_directory", lambda: root)
    with alias.open("r+b"):
        with pytest.raises(OSError), m.windows_training_verifier_custody(exe, pin):
            pytest.fail("existing writer admitted")
    with m.windows_training_verifier_custody(exe, pin):
        assert exe.read_bytes() == b"fixture, never executed"
        with pytest.raises(OSError):
            alias.open("r+b")
        with pytest.raises(OSError):
            exe.rename(exe.with_name("other.exe"))
