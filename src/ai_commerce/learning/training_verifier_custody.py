"""Hold the exact independently enrolled Windows system verifier during checks."""
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import stat

from ai_commerce.remote._private_state import _linked, _windows_handle


def _windows_system_directory():
    if os.name != "nt":
        raise ValueError("TRAINING_VERIFIER_CUSTODY_UNVERIFIED")
    import ctypes
    from ctypes import wintypes
    import sys

    if sys.maxsize <= 2**32:
        raise ValueError("TRAINING_VERIFIER_CUSTODY_UNVERIFIED")
    buf = ctypes.create_unicode_buffer(32768)
    get_dir = ctypes.WinDLL("kernel32", use_last_error=True).GetSystemDirectoryW
    get_dir.argtypes = (wintypes.LPWSTR, wintypes.UINT)
    get_dir.restype = wintypes.UINT
    if not 0 < get_dir(buf, len(buf)) < len(buf):
        raise ValueError("TRAINING_VERIFIER_CUSTODY_UNVERIFIED")
    return Path(buf.value)


def _read_handle(handle, close):
    import msvcrt

    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close(handle)
        raise
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def windows_training_verifier_custody(path: Path, expected_sha256: str):
    """Deny write and delete sharing while the exact verifier is used."""
    expected_path = _windows_system_directory() / "OpenSSH" / "ssh-keygen.exe"
    if (not isinstance(path, Path) or not expected_path.is_absolute() or path != expected_path
            or type(expected_sha256) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None):
        raise ValueError("TRAINING_VERIFIER_CUSTODY_UNVERIFIED")
    limit = 16 * 1024 * 1024
    with ExitStack() as stack:
        for parent in reversed(path.parents):
            if _linked(parent.lstat()):
                raise ValueError("TRAINING_VERIFIER_CUSTODY_UNVERIFIED")
            handle, release = _windows_handle(parent, os.O_RDONLY, directory=True)
            stack.callback(release, handle)
        handle, release = _windows_handle(path, os.O_RDONLY, read_only_share=True)
        with _read_handle(handle, release) as binary:
            opened, named = os.fstat(binary.fileno()), path.lstat()
            raw = binary.read(limit + 1)
            # A system servicing hardlink is legitimate; access sharing is
            # enforced on the held file object, not on one pathname.
            if (not stat.S_ISREG(opened.st_mode) or _linked(opened) or _linked(named)
                    or not os.path.samestat(opened, named) or not 0 < len(raw) <= limit
                    or sha256(raw).hexdigest() != expected_sha256):
                raise ValueError("TRAINING_VERIFIER_CUSTODY_UNVERIFIED")
            yield path
