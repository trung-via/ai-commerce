"""Fixed directional Training exchange under independently provisioned Windows ACLs.

No profile creation, permission changes, signer invocation or deployment. Only
a protected live caller may supply the Run, identities and custody guard. This
module does not grant that authority.
"""
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import os
from secrets import token_hex

from ai_commerce.hostops_v3.security import windows_identity
from ai_commerce.remote._private_state import _regular, _windows_handle
from .training_operator_protocol import check, hx, _SID

_NAMES = {
    ("owner", "challenge"): "challenge.json",
    ("owner", "admission"): "admission.json",
    ("owner", "enrollment"): "enrollment.json",
    ("owner", "start"): "start.json",
    ("owner", "request-1"): "request-1.json",
    ("owner", "request-2"): "request-2.json",
    ("grader", "ready"): "ready.json",
    ("grader", "response-1"): "response-1.json",
    ("grader", "response-2"): "response-2.json",
}
_COMMON_NAME = "AI-Commerce-Training"
_PILOT_DIRECTORY = "HT-PILOT-REAL-01"
# Windows KNOWNFOLDERID FOLDERID_ProgramData (not FOLDERID_LocalAppData).
_PROGRAM_DATA_FOLDER_ID = "62AB5D82-FDC1-4DC3-A9DD-070D1D495D97"
_SYSTEM = "S-1-5-18"
_ADMINISTRATORS = "S-1-5-32-544"
_MAX = 3 * 1024 * 1024


def _fixed_program_data_root():
    from ai_commerce.remote.chrome_acquisition import _native_known_folder

    root = _native_known_folder(_PROGRAM_DATA_FOLDER_ID)
    check(root.is_absolute() and len(root.drive) == 2 and root.drive[1] == ":")
    return root


@contextmanager
def _directory(path, descriptor=None):
    import ctypes as c
    from ctypes import wintypes as w

    k = c.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE)
    k.CreateFileW.restype = w.HANDLE
    k.CloseHandle.argtypes, k.CloseHandle.restype = (w.HANDLE,), w.BOOL
    k.GetFileInformationByHandleEx.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
    k.GetFileInformationByHandleEx.restype = w.BOOL
    # READ_ATTRIBUTES plus READ_CONTROL for exact scoped DACLs, no delete share.
    access = 0x80 | (0x20000 if descriptor is not None else 0)
    handle = k.CreateFileW(str(path), access, 3, None, 3, 0x02200000, None)
    check(handle not in (None, w.HANDLE(-1).value))
    try:
        def guard():
            data = (w.DWORD * 2)()
            check(k.GetFileInformationByHandleEx(handle, 9, c.byref(data), c.sizeof(data))
                  and data[0] & 0x10 and not data[0] & 0x400)
            if descriptor is not None:
                descriptor(handle)
        guard()
        yield guard
        guard()
    finally:
        k.CloseHandle(handle)


@contextmanager
def hold_directional_slot(*, run_sha256, owner_sid, grader_sid, direction, slot, revalidate):
    """Fixed Run and slot only; refuses ambient exchange roots or writable common parents."""
    from .training_operator_native import directional_acl, held_descriptor

    first_grader_read = (run_sha256 is None and direction == "owner"
                         and slot in ("challenge", "admission", "enrollment"))
    check(os.name == "nt" and (hx(run_sha256) or first_grader_read)
          and all(type(s) is str and _SID.fullmatch(s) for s in (owner_sid, grader_sid))
          and owner_sid != grader_sid and type(direction) is str and type(slot) is str
          and (direction, slot) in _NAMES and callable(revalidate))
    writer, reader = (owner_sid, grader_sid) if direction == "owner" else (grader_sid, owner_sid)
    token = windows_identity()
    check(token in ((writer, False), (reader, False))
          and (not first_grader_read or token == (reader, False)))
    root = _fixed_program_data_root()
    common = root / _COMMON_NAME
    # Installed once. The sealed challenge and every effectful wire object
    # bind the exact Run separately; stale bytes in this single pilot are HOLD,
    # not a new directory to create or an authorization to clear the old one.
    run = common / _PILOT_DIRECTORY
    folder = run / direction

    def check_common(handle):
        owner, protected, entries = held_descriptor(handle, count=3)
        check(owner in (_SYSTEM, _ADMINISTRATORS) and protected and set(entries) == {
            (0, 0, 0x1F01FF, owner), (0, 0, 0x1200A9, owner_sid), (0, 0, 0x1200A9, grader_sid),
        })

    def check_direction(handle):
        try:
            owned = held_descriptor(handle, count=2)
        except ValueError:
            admin, protected, entries = held_descriptor(handle, count=3)
            check(admin in (_SYSTEM, _ADMINISTRATORS) and protected and set(entries) == {
                (0, 0, 0x1F01FF, admin), (0, 0, 0x1F01FF, writer), (0, 0, 0x1200A9, reader),
            })
        else:
            directional_acl(*owned, writer=writer, reader=reader, directory=True)

    with ExitStack() as held:
        revalidate()
        guards = [held.enter_context(_directory(x)) for x in (*reversed(root.parents), root)]
        guards.extend(held.enter_context(_directory(x, check_common)) for x in (common, run))
        guards.append(held.enter_context(_directory(folder, check_direction)))

        def guard():
            revalidate()
            check(windows_identity() == token and folder.resolve(strict=True) == folder)
            for fn in guards:
                fn()
            revalidate()

        guard()
        exchange = _DirectionalSlot(folder / _NAMES[(direction, slot)], writer, reader, token, guard)
        try:
            yield exchange
            guard()
        finally:
            exchange._closed = True


def registered_owner_peer(grader_sid):
    """Kernel-read the other exact fixed-pilot peer, never caller JSON."""
    from contextlib import ExitStack
    from .training_operator_native import held_descriptor

    check(os.name == "nt" and windows_identity() == (grader_sid, False))
    root = _fixed_program_data_root()
    fixed = root / _COMMON_NAME / _PILOT_DIRECTORY
    peers = []

    def prove(handle):
        owner, protected, entries = held_descriptor(handle, count=3)
        candidates = [sid for kind,flags,mask,sid in entries
                      if (kind,flags,mask)==(0,0,0x1200A9) and sid != grader_sid]
        check(owner in (_SYSTEM,_ADMINISTRATORS) and protected and len(candidates)==1
              and set(entries)=={(0,0,0x1F01FF,owner),(0,0,0x1200A9,grader_sid),
                                 (0,0,0x1200A9,candidates[0])})
        peers.append(candidates[0])

    with ExitStack() as held:
        for path in (*reversed(root.parents),root):
            held.enter_context(_directory(path))
        held.enter_context(_directory(fixed.parent,prove))
        held.enter_context(_directory(fixed,prove))
        check(len(set(peers))==1)
        peer = peers[0]
    check(len(set(peers))==1)
    return peer


def provision_fixed_pilot_directories(*, owner_sid, grader_sid, release_files, release_pin, revalidate):
    """Attended elevated one-time layout only; no SetOwner/privilege/group grants.

    All directories are requested under BUILTIN Administrators, whose real
    ownership must be assignable by the caller's existing elevated token.
    Fixed per-peer file writers remain their own Windows SID. No retry or
    replacement after existing or partial layout.
    """
    check(os.name == "nt" and all(type(s) is str and _SID.fullmatch(s) for s in (owner_sid, grader_sid))
          and owner_sid != grader_sid and windows_identity() == (owner_sid, True) and callable(revalidate)
          and type(release_files) is dict and 0 < len(release_files) <= 4096
          and type(release_pin) is bytes and 0 < len(release_pin) <= 256)
    root = _fixed_program_data_root()
    import ctypes as c
    from ctypes import wintypes as w
    from pathlib import PurePosixPath
    import re
    from .training_operator_native import held_descriptor

    k = c.WinDLL("kernel32", use_last_error=True)
    a = c.WinDLL("advapi32", use_last_error=True)
    class Security(c.Structure):
        _fields_ = [("size",w.DWORD),("descriptor",c.c_void_p),("inherit",w.BOOL)]
    a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        w.LPCWSTR,w.DWORD,c.POINTER(c.c_void_p),c.POINTER(w.DWORD),
    )
    a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
    k.CreateDirectoryW.argtypes, k.CreateDirectoryW.restype = (w.LPCWSTR,c.POINTER(Security)), w.BOOL
    k.LocalFree.argtypes, k.LocalFree.restype = (c.c_void_p,), c.c_void_p
    k.CreateFileW.argtypes = (w.LPCWSTR,w.DWORD,w.DWORD,c.POINTER(Security),w.DWORD,w.DWORD,w.HANDLE)
    k.CreateFileW.restype = w.HANDLE
    k.CloseHandle.argtypes, k.CloseHandle.restype = (w.HANDLE,), w.BOOL
    k.WriteFile.argtypes = (w.HANDLE,c.c_void_p,w.DWORD,c.POINTER(w.DWORD),c.c_void_p)
    k.WriteFile.restype = w.BOOL
    k.ReadFile.argtypes, k.ReadFile.restype = k.WriteFile.argtypes, w.BOOL
    k.SetFilePointerEx.argtypes = (w.HANDLE,c.c_longlong,c.c_void_p,w.DWORD)
    k.SetFilePointerEx.restype = w.BOOL
    k.FlushFileBuffers.argtypes, k.FlushFileBuffers.restype = (w.HANDLE,), w.BOOL
    common = root / _COMMON_NAME
    pilot = common / _PILOT_DIRECTORY
    read, full = 0x1200A9, 0x1F01FF

    total = 0
    entries = []
    for name, raw in release_files.items():
        check(type(name) is str and type(raw) is bytes and 0 < len(raw) <= 2 * 1024 * 1024)
        rel = PurePosixPath(name)
        check(not rel.is_absolute() and rel.as_posix() == name and 2 <= len(rel.parts) <= 12
              and rel.parts[0] == "ai_commerce" and rel.suffix == ".py"
              and all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}", part) for part in rel.parts))
        total += len(raw)
        check(total <= 64 * 1024 * 1024)
        entries.append((rel, raw))

    def make(held, path, permissions):
        revalidate()
        admin = _ADMINISTRATORS
        expected = {(0,0,full,admin), *((0,0,access,sid) for sid,access in permissions)}
        sddl = "O:BAG:BAD:P(A;;FA;;;BA)" + "".join(f"(A;;0x{access:x};;;{sid})" for sid,access in permissions)
        descriptor = c.c_void_p()
        check(a.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl,1,c.byref(descriptor),None))
        try:
            attrs = Security(c.sizeof(Security),descriptor,False)
            check(k.CreateDirectoryW(str(path),c.byref(attrs)))
        finally:
            k.LocalFree(descriptor)

        def prove(handle):
            owner, protected, entries = held_descriptor(handle, count=3)
            check(owner == admin and protected and set(entries) == expected)

        held.enter_context(_directory(path, prove))
        revalidate()

    with ExitStack() as held:
        revalidate()
        for ancestor in (*reversed(root.parents),root):
            held.enter_context(_directory(ancestor))
        for path in (common,pilot,pilot/"owner",pilot/"grader",pilot/"release"):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise ValueError("TRAINING_FIXED_PILOT_ALREADY_PRESENT")
        peers = ((owner_sid, read), (grader_sid, read))
        make(held, common, peers)
        make(held, pilot, peers)
        make(held, pilot/"owner", ((owner_sid, full), (grader_sid, read)))
        make(held, pilot/"grader", ((grader_sid, full), (owner_sid, read)))
        release = pilot/"release"/"src"
        make(held, release.parent, peers)
        make(held, release, peers)
        parents = {release}
        # Only exact source bytes in the separate grader release; no app data,
        # native registry, signing keys, site packages, or arbitrary paths.
        def write_public(destination, raw):
            revalidate()
            descriptor = c.c_void_p()
            read_only = 0x120089
            sd = "O:BAG:BAD:P(A;;FA;;;BA)" + "".join(f"(A;;0x{read_only:x};;;{sid})" for sid,_ in peers)
            check(a.ConvertStringSecurityDescriptorToSecurityDescriptorW(sd,1,c.byref(descriptor),None))
            try:
                attrs = Security(c.sizeof(Security),descriptor,False)
                file = k.CreateFileW(str(destination),0xC0020000,1,c.byref(attrs),1,0x00200080,None)
            finally:
                k.LocalFree(descriptor)
            check(file not in (None,w.HANDLE(-1).value))
            try:
                written = w.DWORD()
                buffer = c.create_string_buffer(raw)
                check(k.WriteFile(file, buffer, len(raw), c.byref(written), None)
                      and written.value == len(raw) and k.FlushFileBuffers(file))
                observed, count = c.create_string_buffer(len(raw)+1), w.DWORD()
                check(k.SetFilePointerEx(file,0,None,0) and k.ReadFile(file,observed,len(raw)+1,c.byref(count),None)
                      and count.value == len(raw) and observed.raw[:count.value] == raw)
                owner, protected, aces = held_descriptor(file, count=3)
                check(owner == _ADMINISTRATORS and protected and set(aces) == {
                    (0,0,full,_ADMINISTRATORS),(0,0,read_only,owner_sid),(0,0,read_only,grader_sid),
                })
            finally:
                k.CloseHandle(file)
            revalidate()

        for rel, raw in sorted(entries):
            destination = release.joinpath(*rel.parts)
            for folder in reversed(destination.parents):
                if folder != release and release in folder.parents and folder not in parents:
                    with ExitStack() as path_guard:
                        make(path_guard, folder, peers)
                    parents.add(folder)
            write_public(destination, raw)
        # Readiness marker last. A partial install has no trusted source pin.
        write_public(release.parent/"source.enrolled", release_pin)
        revalidate()


def _new_stage(path, *, writer, reader):
    import ctypes as c
    from ctypes import wintypes as w

    class SecurityAttributes(c.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]

    a = c.WinDLL("advapi32", use_last_error=True)
    k = c.WinDLL("kernel32", use_last_error=True)
    convert = a.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = (w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.c_void_p)
    convert.restype = w.BOOL
    k.LocalFree.argtypes, k.LocalFree.restype = (c.c_void_p,), c.c_void_p
    k.CreateFileW.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(SecurityAttributes),
                              w.DWORD, w.DWORD, w.HANDLE)
    k.CreateFileW.restype = w.HANDLE
    k.CloseHandle.argtypes, k.CloseHandle.restype = (w.HANDLE,), w.BOOL
    check(_SID.fullmatch(writer) and _SID.fullmatch(reader) and writer != reader)
    sd = c.c_void_p()
    check(convert(f"D:P(A;;0x1f01ff;;;{writer})(A;;0x120089;;;{reader})", 1, c.byref(sd), None))
    try:
        attributes = SecurityAttributes(c.sizeof(SecurityAttributes), sd, False)
        # New file only. Generic read/write and DELETE allow the existing held
        # no-replace rename; nobody can share a writer or a deleter.
        handle = k.CreateFileW(str(path), 0xC0010000, 1, c.byref(attributes), 1, 0x00200000, None)
        if handle in (None, w.HANDLE(-1).value):
            raise OSError(c.get_last_error(), "TRAINING_DIRECTIONAL_STAGE_UNKNOWN")
        return handle, k.CloseHandle
    finally:
        k.LocalFree(sd)


@contextmanager
def _stream(handle, close, *, write):
    import msvcrt
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | (os.O_RDWR if write else os.O_RDONLY))
    except BaseException:
        close(handle)
        raise
    try:
        stream = os.fdopen(fd, "r+b" if write else "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        yield stream


class _DirectionalSlot:
    def __init__(self, final, writer, reader, token, guard):
        self._final, self._writer, self._reader = final, writer, reader
        self._token, self._guard, self._closed = token, guard, False

    def _same(self, path, opened, stream, handle):
        from .training_operator_native import check_held_directional_acl
        self._guard()
        named, held = path.lstat(), os.fstat(stream.fileno())
        check(_regular(named) and _regular(held)
              and os.path.samestat(opened, named) and os.path.samestat(opened, held))
        check_held_directional_acl(handle, writer=self._writer, reader=self._reader, directory=False)

    @contextmanager
    def read(self, limit):
        check(not self._closed and type(limit) is int and 0 < limit <= _MAX)
        self._guard()
        try:
            handle, close = _windows_handle(self._final, os.O_RDONLY, read_only_share=True)
        except FileNotFoundError:
            self._guard()
            yield None
            self._guard()
            return
        with _stream(handle, close, write=False) as stream:
            opened = os.fstat(stream.fileno())
            self._same(self._final, opened, stream, handle)
            data = stream.read(limit + 1)
            check(0 < len(data) <= limit and len(data) == opened.st_size)
            yield data
            self._same(self._final, opened, stream, handle)
            held = os.fstat(stream.fileno())
            check((held.st_size, held.st_mtime_ns, held.st_ctime_ns) ==
                  (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns))

    def _stage_handle(self, stage):
        return _new_stage(stage, writer=self._writer, reader=self._reader)

    def publish_new(self, data):
        """Writer only, stage and rename no replace, never clean up ambiguity."""
        from .training_publication import _rename_held_stage_no_replace

        check(not self._closed and self._token == (self._writer, False)
              and type(data) is bytes and 0 < len(data) <= _MAX)
        self._guard()
        # Detect only this slot's prior stage and reject on bounded uncertainty.
        with os.scandir(self._final.parent) as entries:
            for index, entry in enumerate(entries):
                check(index < 24 and entry.name != self._final.name
                      and not entry.name.startswith(self._final.name + "."))
        stage = self._final.with_name(self._final.name + "." + token_hex(16) + ".part")
        handle, close = self._stage_handle(stage)
        with _stream(handle, close, write=True) as stream:
            opened = os.fstat(stream.fileno())
            self._same(stage, opened, stream, handle)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            self._same(stage, opened, stream, handle)
            stream.seek(0)
            check(stream.read(len(data) + 1) == data)
            _rename_held_stage_no_replace(handle, self._final)
            self._same(self._final, opened, stream, handle)
            stream.seek(0)
            check(stream.read(len(data) + 1) == data)
        self._guard()
        return sha256(data).hexdigest()


# Owner-local storage deliberately does not claim directional account isolation.
# Fixed names, exact current owner custody and the same native no-replace
# publication primitive protect against accidental/stale writes. A process
# with the owner's SID can access both logical roles outside this protocol.
_LOCAL_DIRECTORY = "training-v2-operator"


class _OwnerLocalSlot(_DirectionalSlot):
    def __init__(self, final, owner, token, guard, *, may_publish):
        super().__init__(final, owner, owner, token, guard)
        check(type(may_publish) is bool)
        self._may_publish = may_publish

    def publish_new(self, data):
        check(self._may_publish)  # logical role guard, not OS isolation
        return super().publish_new(data)

    def _same(self, path, opened, stream, handle):
        from ai_commerce.wakehub_runtime.runner import _private_identity
        self._guard()
        named, held = path.lstat(), os.fstat(stream.fileno())
        check(_regular(named) and _regular(held)
              and os.path.samestat(opened, named) and os.path.samestat(opened, held)
              and _private_identity(path) == self._writer)

    def _stage_handle(self, stage):
        return _windows_handle(stage, os.O_RDWR | os.O_CREAT | os.O_EXCL,
                               new_file_owner_sid=self._writer, rename_stage=True)


@contextmanager
def hold_operator_slot(*, trust_mode, config, repository_root, role, run_sha256,
                       owner_sid, grader_sid, direction, slot, revalidate):
    """One protected mode-selection boundary; never choose mode from a wire record."""
    from pathlib import Path
    from .training_admission import ISOLATED_ACCOUNT, OWNER_LOCAL_TRUE_FLAT
    from ai_commerce.wakehub_runtime.runner import _private_access, _private_identity
    if trust_mode == ISOLATED_ACCOUNT:
        with hold_directional_slot(run_sha256=run_sha256, owner_sid=owner_sid,
                                   grader_sid=grader_sid, direction=direction, slot=slot,
                                   revalidate=revalidate) as exchange:
            yield exchange
        return
    check(trust_mode == OWNER_LOCAL_TRUE_FLAT and os.name == "nt"
          and hx(run_sha256) and owner_sid == grader_sid and _SID.fullmatch(owner_sid)
          and role in ("owner", "grader") and (direction, slot) in _NAMES
          and isinstance(config, Path) and config.is_absolute()
          and config.parts[-3:] == ("AI-Commerce", "WakeHub", "runtime-config.json")
          and isinstance(repository_root, Path) and repository_root.is_absolute()
          and callable(revalidate))
    path = config.parent / _LOCAL_DIRECTORY / _NAMES[(direction, slot)]
    token = (owner_sid, False)
    def guard():
        revalidate()
        check(windows_identity() == token and _private_identity(config) == owner_sid
              and _private_identity(path.parent) == owner_sid
              and path.parent.resolve(strict=True) == path.parent)
        revalidate()
    with _private_access(path, repository_root) as (owner, _):
        check(owner == owner_sid)
        guard()
        exchange = _OwnerLocalSlot(path, owner_sid, token, guard, may_publish=direction == role)
        try:
            yield exchange
            guard()
        finally:
            exchange._closed = True
