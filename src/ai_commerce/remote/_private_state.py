"""Bounded private JSON transactions; locks survive process crashes as OS locks.

The containing directory is provisioned by the trusted local operator. Never
unlink the lock file, reclaim a lock by age, or follow links/reparse points.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import stat
import time

from .conversation_binding import BindingError, _decode_unique


class PrivateStateError(ValueError):
    pass


def _linked(info) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _regular(info) -> bool:
    return stat.S_ISREG(info.st_mode) and not _linked(info) and info.st_nlink == 1


def _windows_handle(path: Path, flags: int, *, directory: bool = False,
                    new_file_owner_sid: str | None = None, read_only_share: bool = False,
                    rename_stage: bool = False):
    """Open the reparse point itself; deny rename/delete while the handle lives."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    access = 0x80 if directory else 0x80000000
    if not directory and flags & (os.O_WRONLY | os.O_RDWR):
        access |= 0x40000000
    if new_file_owner_sid is not None and flags & os.O_CREAT:
        # SetSecurityInfo needs WRITE_OWNER on a just-created handle.
        # No extra permission or ownership change is requested for existing files.
        access |= 0x00080000
    if read_only_share and (directory or flags != os.O_RDONLY or new_file_owner_sid is not None):
        raise PrivateStateError("PATH_UNSAFE")
    if (type(rename_stage) is not bool or rename_stage and (
            directory or read_only_share or not new_file_owner_sid
            or flags != (os.O_RDWR | os.O_CREAT | os.O_EXCL))):
        raise PrivateStateError("PATH_UNSAFE")
    if rename_stage:
        # DELETE allows FileRenameInfo on this just-created handle. The
        # share mask below still denies other writers and deleters.
        access |= 0x00010000
    creation = 1 if flags & os.O_EXCL else 4 if flags & os.O_CREAT else 3
    handle = create(str(path), access, 1 if read_only_share or rename_stage else 3, None, creation,
                    0x00200000 | (0x02000000 if directory else 0), None)
    created_new = bool(flags & os.O_CREAT) and (
        bool(flags & os.O_EXCL) or ctypes.get_last_error() != 183)
    if handle == wintypes.HANDLE(-1).value:
        code = ctypes.get_last_error()
        if code in (2, 3):
            raise FileNotFoundError
        raise OSError(code, "PRIVATE_STATE_OPEN_FAILED")

    class AttributeTag(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]

    info = AttributeTag()
    query = kernel.GetFileInformationByHandleEx
    query.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    query.restype = wintypes.BOOL
    if not query(handle, 9, ctypes.byref(info), ctypes.sizeof(info)) or info.attributes & 0x400:
        close(handle)
        raise PrivateStateError("PATH_UNSAFE")
    if created_new and new_file_owner_sid is not None:
        # Elevated Windows tokens may default to BUILTIN\\Administrators as
        # owner even in a correctly restricted per-operator directory.
        # Assign the independently authenticated operator SID to NEW files
        # only. An existing unexpected owner must fail HandoffStore._permissions.
        # This runs before returning a usable handle, inside the private parent.
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi.ConvertStringSidToSidW.argtypes = (
            wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p))
        advapi.ConvertStringSidToSidW.restype = wintypes.BOOL
        advapi.GetSecurityInfo.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
        advapi.GetSecurityInfo.restype = wintypes.DWORD
        advapi.EqualSid.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        advapi.EqualSid.restype = wintypes.BOOL
        advapi.SetSecurityInfo.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
        advapi.SetSecurityInfo.restype = wintypes.DWORD
        kernel.LocalFree.argtypes = (ctypes.c_void_p,)
        kernel.LocalFree.restype = ctypes.c_void_p
        owner_sid = ctypes.c_void_p()
        actual_owner = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        try:
            if not advapi.ConvertStringSidToSidW(new_file_owner_sid, ctypes.byref(owner_sid)):
                raise PrivateStateError("OWNER_PROVISION_FAILED")
            # Prove ownership from the same open handle before requesting a change.
            # Windows can deny reassignment even when the file already has this SID.
            status = advapi.GetSecurityInfo(handle, 1, 1, ctypes.byref(actual_owner),
                                            None, None, None, ctypes.byref(descriptor))
            owner_matches = status == 0 and actual_owner and advapi.EqualSid(actual_owner, owner_sid)
            if not owner_matches and advapi.SetSecurityInfo(handle, 1, 1, owner_sid, None, None, None):
                raise PrivateStateError("OWNER_PROVISION_FAILED")
        except BaseException:
            close(handle)
            raise
        finally:
            if descriptor:
                kernel.LocalFree(descriptor)
            if owner_sid:
                kernel.LocalFree(owner_sid)
    return handle, close


class _Transaction:
    def __init__(self, state, directory_fd=None, *, new_file_owner_sid=None):
        self.state = state
        self.directory_fd = directory_fd
        self.new_file_owner_sid = new_file_owner_sid

    def open(self, name: str, flags: int) -> int:
        if os.name == "nt":
            import msvcrt
            handle, close = _windows_handle(
                self.state.path.parent / name, flags,
                new_file_owner_sid=self.new_file_owner_sid)
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_BINARY | (os.O_RDWR if flags &
                                           (os.O_WRONLY | os.O_RDWR) else os.O_RDONLY))
            except BaseException:
                close(handle)
                raise
        else:
            fd = os.open(name, flags | os.O_NOFOLLOW, 0o600, dir_fd=self.directory_fd)
        if not _regular(os.fstat(fd)):
            os.close(fd)
            raise PrivateStateError("PATH_UNSAFE")
        return fd

    def read(self, default: dict) -> dict:
        try:
            fd = self.open(self.state.path.name, os.O_RDONLY)
        except FileNotFoundError:
            return default
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(self.state.max_bytes + 1)
        if len(raw) > self.state.max_bytes:
            raise PrivateStateError("TOO_LARGE")
        try:
            return _decode_unique(raw.decode("utf-8"))
        except BindingError:
            raise PrivateStateError("DUPLICATE_KEY") from None
        except (UnicodeError, ValueError, RecursionError):
            raise PrivateStateError("INVALID") from None

    def write(self, data: dict) -> None:
        raw = json.dumps(data, sort_keys=True, ensure_ascii=True, allow_nan=False).encode("utf-8")
        if len(raw) > self.state.max_bytes:
            raise PrivateStateError("TOO_LARGE")
        # Validate an existing destination without following it. Replacing it
        # later cannot redirect a write through a final-component symlink.
        try:
            fd = self.open(self.state.path.name, os.O_RDONLY)
        except FileNotFoundError:
            pass
        else:
            os.close(fd)
        temporary = self.state.path.name + "." + secrets.token_hex(16) + ".part"
        fd = self.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if os.name == "nt":
                os.replace(self.state.path.parent / temporary, self.state.path)
            else:
                os.replace(temporary, self.state.path.name, src_dir_fd=self.directory_fd,
                           dst_dir_fd=self.directory_fd)
                os.fsync(self.directory_fd)
        finally:
            try:
                if os.name == "nt":
                    os.unlink(self.state.path.parent / temporary)
                else:
                    os.unlink(temporary, dir_fd=self.directory_fd)
            except FileNotFoundError:
                pass


class PrivateJsonState:
    def __init__(self, path: Path, repository_root: Path, *, label: str, max_bytes: int = 131072):
        self.path, self.repository_root = Path(path), Path(repository_root)
        self.label, self.max_bytes = label, max_bytes
        self._check_location()

    def _check_location(self, *, include_leaf: bool = True):
        try:
            if (not self.path.is_absolute() or not self.repository_root.is_absolute() or
                    ".." in self.path.parts or self.path.drive.startswith("\\\\") or
                    ":" in self.path.name or self.path.name.endswith((".", " "))):
                raise PrivateStateError("LOCATION_INVALID")
            parts = ([*reversed(self.path.parents), self.path]
                     if include_leaf else reversed(self.path.parents))
            for part in parts:
                try:
                    info = part.lstat()
                except FileNotFoundError:
                    continue
                if _linked(info):
                    raise PrivateStateError("LOCATION_INVALID")
            resolved = (self.path.resolve() if include_leaf
                        else self.path.parent.resolve() / self.path.name)
            root = self.repository_root.resolve()
            if resolved == root or root in resolved.parents:
                raise PrivateStateError("LOCATION_INVALID")
            if include_leaf and self.path.exists() and not _regular(self.path.lstat()):
                raise PrivateStateError("LOCATION_INVALID")
        except (OSError, ValueError, RuntimeError):
            raise PrivateStateError(self.label + "_LOCATION_INVALID") from None

    @contextmanager
    def locked(self, *, wait_seconds: float = 5, new_file_owner_sid: str | None = None):
        """One OS lock covers the entire read/validate/modify/replace operation."""
        if type(wait_seconds) not in (int, float) or not 0 <= wait_seconds <= 5:
            raise PrivateStateError(self.label + "_LOCK_BUDGET_INVALID")
        if new_file_owner_sid is not None and (
                os.name != "nt" or not isinstance(new_file_owner_sid, str) or
                not new_file_owner_sid.startswith("S-1-")):
            raise PrivateStateError(self.label + "_OWNER_PROVISION_INVALID")
        directories, lock_fd, unlock = [], None, None
        try:
            self._check_location(include_leaf=False)
            if os.name == "nt":
                for part in reversed(self.path.parents):
                    directories.append(_windows_handle(part, 0, directory=True))
                transaction = _Transaction(self, new_file_owner_sid=new_file_owner_sid)
            elif os.name == "posix" and hasattr(os, "O_NOFOLLOW"):
                directory_fd = os.open(self.path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                directories.append(directory_fd)
                for part in self.path.parent.parts[1:]:
                    directory_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                           dir_fd=directory_fd)
                    directories.append(directory_fd)
                transaction = _Transaction(self, directory_fd)
            else:
                raise PrivateStateError("LOCKING_UNSUPPORTED")
            lock_fd = transaction.open(self.path.name + ".lock", os.O_RDWR | os.O_CREAT)
            deadline = time.monotonic() + wait_seconds
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(lock_fd, 0, os.SEEK_SET)
                        msvcrt.locking(lock_fd, msvcrt.LK_NBLCK, 1)
                        unlock = lambda: msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        unlock = lambda: fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise PrivateStateError("BUSY") from None
                    time.sleep(0.01)
            self._check_location()
            yield transaction
        except PrivateStateError as exc:
            code = str(exc)
            raise PrivateStateError(code if code.startswith(self.label + "_") else
                                    self.label + "_" + code) from None
        except (OSError, RecursionError):
            raise PrivateStateError(self.label + "_UNAVAILABLE") from None
        finally:
            if unlock is not None:
                try:
                    unlock()
                except OSError:
                    pass  # Closing the descriptor still releases the OS lock.
            if lock_fd is not None:
                os.close(lock_fd)
            for handle in reversed(directories):
                if os.name == "nt":
                    handle[1](handle[0])
                else:
                    os.close(handle)
