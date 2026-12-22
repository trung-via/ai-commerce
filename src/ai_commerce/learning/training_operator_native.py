"""Windows read-only grader token and exact directional descriptor helpers."""
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path

from ai_commerce.hostops_v3.security import windows_identity
from ai_commerce.remote._private_state import _regular, _windows_handle
from .training_operator_protocol import GraderProcess, _SID, check, hx

_FULL = 0x1F01FF
_READ = 0x120089
_TRAVERSE = 0x1200A9
_LIMIT = 64 * 1024 * 1024
# Windows SAM has a 20-character limit. This OS account is not the SSH principal.
WINDOWS_GRADER_ACCOUNT_ALIAS = "ht-grader-01"
_WINDOWS_SAM_MAX = 20


def installed_local_grader_sid(*, require_standard=False):
    """Resolve only the explicitly enrolled local grader SAM account, read-only."""
    account = WINDOWS_GRADER_ACCOUNT_ALIAS
    check(os.name == "nt" and type(require_standard) is bool
          and account == "ht-grader-01" and 0 < len(account) <= _WINDOWS_SAM_MAX)
    import ctypes as c
    from ctypes import wintypes as w

    k = c.WinDLL("kernel32", use_last_error=True)
    a = c.WinDLL("advapi32", use_last_error=True)
    k.GetComputerNameW.argtypes = (w.LPWSTR, c.POINTER(w.DWORD))
    k.GetComputerNameW.restype = w.BOOL
    name, count = c.create_unicode_buffer(256), w.DWORD(256)
    check(k.GetComputerNameW(name, c.byref(count)) and count.value > 0)
    a.LookupAccountNameW.argtypes = (w.LPCWSTR, w.LPCWSTR, c.c_void_p, c.POINTER(w.DWORD),
                                     w.LPWSTR, c.POINTER(w.DWORD), c.POINTER(w.DWORD))
    a.LookupAccountNameW.restype = w.BOOL
    sid_raw, sid_count = c.create_string_buffer(68), w.DWORD(68)
    domain, domain_count, sid_use = c.create_unicode_buffer(256), w.DWORD(256), w.DWORD()
    check(a.LookupAccountNameW(None, name.value + "\\" + account, sid_raw, c.byref(sid_count),
                               domain, c.byref(domain_count), c.byref(sid_use))
          and sid_use.value == 1 and domain.value.casefold() == name.value.casefold())
    if require_standard:
        group = "S-1-5-32-544"
        a.ConvertStringSidToSidW.argtypes = (w.LPCWSTR,c.POINTER(c.c_void_p))
        a.ConvertStringSidToSidW.restype = w.BOOL
        a.LookupAccountSidW.argtypes = (w.LPCWSTR,c.c_void_p,w.LPWSTR,c.POINTER(w.DWORD),
                                       w.LPWSTR,c.POINTER(w.DWORD),c.POINTER(w.DWORD))
        a.LookupAccountSidW.restype = w.BOOL
        k.LocalFree.argtypes = (w.HLOCAL,)
        admins = c.c_void_p()
        check(a.ConvertStringSidToSidW(group,c.byref(admins)))
        try:
            local_group, builtin = c.create_unicode_buffer(256), c.create_unicode_buffer(256)
            group_count, builtin_count, kind = w.DWORD(256), w.DWORD(256), w.DWORD()
            check(a.LookupAccountSidW(None,admins,local_group,c.byref(group_count),builtin,
                                      c.byref(builtin_count),c.byref(kind)) and bool(local_group.value))
        finally:
            k.LocalFree(admins)
        net = c.WinDLL("netapi32",use_last_error=True)
        net.NetUserGetLocalGroups.argtypes = (w.LPCWSTR,w.LPCWSTR,w.DWORD,w.DWORD,
            c.POINTER(c.c_void_p),w.DWORD,c.POINTER(w.DWORD),c.POINTER(w.DWORD))
        net.NetUserGetLocalGroups.restype = w.DWORD
        net.NetApiBufferFree.argtypes, net.NetApiBufferFree.restype = (c.c_void_p,), w.DWORD
        buf, count, total = c.c_void_p(), w.DWORD(), w.DWORD()
        try:
            status = net.NetUserGetLocalGroups(None, account,0,1,
                                                c.byref(buf),65536,c.byref(count),c.byref(total))
            check(status == 0 and count.value == total.value and count.value <= 256)
            if count.value:
                check(bool(buf))
                rows = c.cast(buf,c.POINTER(w.LPWSTR))
                check(all(type(rows[i]) is str and rows[i].casefold() != local_group.value.casefold()
                          for i in range(count.value)))
        finally:
            if buf:
                net.NetApiBufferFree(buf)
    rendered = w.LPWSTR()
    a.ConvertSidToStringSidW.argtypes = (c.c_void_p, c.POINTER(w.LPWSTR))
    a.ConvertSidToStringSidW.restype = w.BOOL
    k.LocalFree.argtypes = (w.HLOCAL,)
    check(a.ConvertSidToStringSidW(sid_raw, c.byref(rendered)))
    try:
        result = rendered.value
        check(type(result) is str and _SID.fullmatch(result))
        return result
    finally:
        k.LocalFree(c.cast(rendered, w.HLOCAL))


def directional_acl(owner, protected, entries, *, writer, reader, directory):
    check(all(type(s) is str and _SID.fullmatch(s) for s in (writer, reader))
          and owner == writer and writer != reader and protected is True and type(directory) is bool
          and type(entries) is tuple and len(entries) == 2
          and all(type(e) is tuple and len(e) == 4 and all(type(v) is int for v in e[:3])
                  and type(e[3]) is str for e in entries))
    check(set(entries) == {(0, 0, _FULL, writer), (0, 0, _TRAVERSE if directory else _READ, reader)})


def held_descriptor(handle, *, count):
    check(os.name == "nt" and type(handle) is int and handle > 0 and count in (2, 3))
    import ctypes as c
    from ctypes import wintypes as w

    a = c.WinDLL("advapi32", use_last_error=True)
    k = c.WinDLL("kernel32", use_last_error=True)
    p, pp = c.c_void_p, c.POINTER(c.c_void_p)
    for name, args, result in (
        ("GetSecurityInfo", (w.HANDLE,c.c_int,w.DWORD,pp,p,pp,p,pp), w.DWORD),
        ("GetSecurityDescriptorControl", (p,c.POINTER(w.WORD),c.POINTER(w.DWORD)), w.BOOL),
        ("GetAclInformation", (p,p,w.DWORD,c.c_int), w.BOOL),
        ("GetAce", (p,w.DWORD,pp), w.BOOL),
        ("IsValidSid", (p,), w.BOOL), ("GetLengthSid", (p,), w.DWORD),
        ("ConvertSidToStringSidW", (p,c.POINTER(w.LPWSTR)), w.BOOL),
    ):
        function = getattr(a, name)
        function.argtypes, function.restype = args, result
    k.LocalFree.argtypes, k.LocalFree.restype = (p,), p

    def sid(pointer):
        out = w.LPWSTR()
        check(pointer and a.IsValidSid(pointer) and a.ConvertSidToStringSidW(pointer, c.byref(out)))
        try:
            check(_SID.fullmatch(out.value))
            return out.value
        finally:
            k.LocalFree(c.cast(out, p))

    owner, acl, sd = p(), p(), p()
    check(a.GetSecurityInfo(handle,1,5,c.byref(owner),None,c.byref(acl),None,c.byref(sd)) == 0)
    try:
        flags, revision = w.WORD(), w.DWORD()
        info = (w.DWORD * 3)()
        check(acl and a.GetSecurityDescriptorControl(sd,c.byref(flags),c.byref(revision))
              and a.GetAclInformation(acl,info,c.sizeof(info),2) and info[0] == count)
        entries = []
        for i in range(count):
            ace = p()
            check(a.GetAce(acl,i,c.byref(ace)) and ace)
            head = c.string_at(ace,8)
            size = int.from_bytes(head[2:4],"little")
            check(head[0] == 0 and 16 <= size <= 76)
            who = p(ace.value + 8)
            check(a.IsValidSid(who) and a.GetLengthSid(who) == size - 8)
            entries.append((head[0],head[1],int.from_bytes(head[4:8],"little"),sid(who)))
        return sid(owner), bool(flags.value & 0x1000), tuple(entries)
    finally:
        k.LocalFree(sd)


def check_held_directional_acl(handle, *, writer, reader, directory):
    directional_acl(*held_descriptor(handle, count=2), writer=writer, reader=reader, directory=directory)


@contextmanager
def hold_grader_process(expected, *, image: Path, owner_sid: str, owner_session: int,
                        owner_local=False):
    """Keep one exact real process handle. Denial across Standard SIDs is HOLD."""
    check(os.name == "nt" and type(expected) is GraderProcess and expected.elevated is False
          and type(expected.sid) is str and _SID.fullmatch(expected.sid) and _SID.fullmatch(owner_sid)
          and type(owner_local) is bool and ((owner_sid == expected.sid) if owner_local else owner_sid != expected.sid)
          and type(owner_session) is int and owner_session > 0
          and type(expected.session) is int and 0 < expected.session <= 0xffffffff
          and ((expected.session == owner_session) if owner_local else expected.session != owner_session)
          and type(expected.pid) is int and 0 < expected.pid <= 0xffffffff
          and (not owner_local or expected.pid != os.getpid())
          and type(expected.created_filetime) is int and 0 < expected.created_filetime < 2**63
          and hx(expected.image_sha256) and isinstance(image, Path) and image.is_absolute()
          and image.resolve(strict=True) == image and windows_identity() == (owner_sid,False))
    import ctypes as c
    from ctypes import wintypes as w
    import msvcrt

    k = c.WinDLL("kernel32",use_last_error=True)
    for name, args, result in (
        ("OpenProcess",(w.DWORD,w.BOOL,w.DWORD),w.HANDLE), ("CloseHandle",(w.HANDLE,),w.BOOL),
        ("WaitForSingleObject",(w.HANDLE,w.DWORD),w.DWORD),
        ("GetProcessTimes",(w.HANDLE,) + (c.POINTER(w.FILETIME),)*4,w.BOOL),
        ("ProcessIdToSessionId",(w.DWORD,c.POINTER(w.DWORD)),w.BOOL),
        ("QueryFullProcessImageNameW",(w.HANDLE,w.DWORD,w.LPWSTR,c.POINTER(w.DWORD)),w.BOOL),
    ):
        function = getattr(k,name)
        function.argtypes,function.restype = args,result
    process = k.OpenProcess(0x101000,False,expected.pid)
    check(bool(process))
    try:
        handle, close = _windows_handle(image,os.O_RDONLY,read_only_share=True)
        try:
            fd = msvcrt.open_osfhandle(handle,os.O_RDONLY | os.O_BINARY)
        except BaseException:
            close(handle)
            raise
        try:
            stream = os.fdopen(fd,"rb")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            opened = os.fstat(stream.fileno())
            check(_regular(opened) and 0 < opened.st_size <= _LIMIT)
            raw = stream.read(opened.st_size + 1)
            check(len(raw) == opened.st_size and sha256(raw).hexdigest() == expected.image_sha256)

            def guard():
                check(k.WaitForSingleObject(process,0) == 258 and windows_identity() == (owner_sid,False))
                created, dead, kt, ut = (w.FILETIME() for _ in range(4))
                session, n = w.DWORD(), w.DWORD(32768)
                path = c.create_unicode_buffer(n.value)
                actual, named = os.fstat(stream.fileno()), image.lstat()
                check(k.GetProcessTimes(process,c.byref(created),c.byref(dead),c.byref(kt),c.byref(ut))
                      and k.ProcessIdToSessionId(expected.pid,c.byref(session))
                      and k.QueryFullProcessImageNameW(process,0,path,c.byref(n))
                      and ((int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)) == expected.created_filetime
                      and session.value == expected.session and Path(path.value) == image
                      and windows_identity(process) == (expected.sid,False)
                      and _regular(named) and os.path.samestat(opened,named) and os.path.samestat(opened,actual)
                      and (opened.st_size,opened.st_mtime_ns,opened.st_ctime_ns)
                      == (actual.st_size,actual.st_mtime_ns,actual.st_ctime_ns)
                      and k.WaitForSingleObject(process,0) == 258)
            guard()
            try:
                yield guard
            finally:
                guard()
    finally:
        k.CloseHandle(process)
