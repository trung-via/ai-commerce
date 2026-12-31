"""Read an explicitly selected local media input; no discovery, PLAY or external acquisition.

The existing library consumer supplies the already-resolved immutable item/file
identity, exact length and owner-local stream URL. URLs/headers remain in memory;
no server operation is constructed here. A caller must serialize a given cache ID.
"""
from dataclasses import dataclass, field
from hashlib import sha256
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler


class LocalInputError(ValueError):
    """Sanitized transport/result reason; never contains URL or credentials."""


@dataclass(frozen=True)
class SelectedLibraryStream:
    library_id: str
    item_id: str
    file_index: int
    length: int
    filename: str
    url: str = field(repr=False)
    headers: tuple = field(default=(), repr=False)
    existing_local_file: Path | None = field(default=None, repr=False)


@dataclass(frozen=True)
class LocalInput:
    path: Path
    source_id: str
    byte_count: int
    content_sha256: str
    disposition: str

    def receipt(self):
        return dict(source_id=self.source_id, byte_count=self.byte_count,
                    content_sha256=self.content_sha256, disposition=self.disposition)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _ensure(ok, reason):
    if not ok:
        raise LocalInputError(reason)


def _local_file(path):
    path = Path(path)
    _ensure(not str(path).startswith(('\\\\', '//')) and path.is_file(), 'LOCAL_FILE_UNAVAILABLE')
    resolved = path.resolve()
    _ensure(not str(resolved).startswith(('\\\\', '//')), 'LOCAL_FILE_UNAVAILABLE')
    return resolved


def _digest(path):
    h = sha256()
    count = 0
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
            count += len(block)
    return count, h.hexdigest()


def _finish(path, identity, disposition, expected=None):
    count, checksum = _digest(path)
    _ensure(count > 0 and (expected is None or count == expected), 'LOCAL_FILE_LENGTH_MISMATCH')
    return LocalInput(path.resolve(), identity or checksum, count, checksum, disposition)


def _identity(handle):
    _ensure(isinstance(handle.library_id, str) and bool(handle.library_id) and
            isinstance(handle.item_id, str) and bool(handle.item_id) and
            type(handle.file_index) is int and handle.file_index >= 0 and
            type(handle.length) is int and handle.length > 0, 'SELECTED_HANDLE_INVALID')
    # Canonical opaque key, independent of display name and ephemeral URL/token.
    return sha256(json.dumps([handle.library_id, handle.item_id, handle.file_index, handle.length],
                             separators=(',', ':'), ensure_ascii=True).encode('ascii')).hexdigest()


def _request(handle, offset, timeout):
    try:
        url = urlsplit(handle.url)
        _ensure(url.scheme == 'http' and url.hostname in ('127.0.0.1', '::1') and
                url.port is not None and not url.username and not url.password and not url.fragment,
                'LOCAL_STREAM_ONLY')
        headers = {}
        for key, value in handle.headers:
            _ensure(key.lower() not in ('range', 'host', 'accept-encoding'), 'RESERVED_HEADER')
            headers[key] = value
        headers['Accept-Encoding'] = 'identity'
        if offset:
            headers['Range'] = f'bytes={offset}-'
        return build_opener(ProxyHandler({}), _NoRedirect()).open(
            Request(handle.url, headers=headers, method='GET'), timeout=timeout)
    except LocalInputError:
        raise
    except HTTPError as exc:
        exc.close()
        raise LocalInputError("LOCAL_STREAM_UNAVAILABLE") from None
    except (URLError, OSError, ValueError, TypeError):
        raise LocalInputError('LOCAL_STREAM_UNAVAILABLE') from None


def materialize_local_input(selection, cache_dir=None, *, timeout=15):
    """Return a local file receipt or cache one already selected library stream.

    An interrupted transfer preserves only the distinct ID-based .part bytes.
    Retry with the same selected handle resumes, or restarts when Range ignored.
    A successful complete file is atomically renamed; existing local files and
    completed cache entries are reused, without contacting the server.
    """
    if not isinstance(selection, SelectedLibraryStream):
        return _finish(_local_file(selection), None, 'EXISTING_LOCAL')
    identity = _identity(selection)
    if selection.existing_local_file is not None:
        return _finish(_local_file(selection.existing_local_file), identity, 'EXISTING_LIBRARY_LOCAL', selection.length)
    _ensure(cache_dir is not None, 'CACHE_DIRECTORY_REQUIRED')
    root = Path(cache_dir)
    _ensure(not str(root).startswith(('\\\\', '//')), 'LOCAL_CACHE_ONLY')
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()
    _ensure(not str(root).startswith(('\\\\', '//')), 'LOCAL_CACHE_ONLY')
    ext = Path(selection.filename).suffix.lower()
    _ensure(ext in ('.mp4', '.mkv', '.mov', '.m4v', '.webm'), 'MEDIA_EXTENSION_UNSUPPORTED')
    dest, part = root / (identity + ext), root / (identity + ext + '.part')
    _ensure(not dest.is_symlink() and not part.is_symlink(), 'CACHE_LINK_REFUSED')
    if dest.exists():
        return _finish(dest, identity, 'REUSED_CACHE', selection.length)
    offset = part.stat().st_size if part.exists() else 0
    _ensure(offset <= selection.length, 'PART_LENGTH_INVALID')
    if offset == selection.length:
        # A complete part cannot itself prove successful transport termination.
        # Restart to establish an intact response before atomic commit.
        offset = 0
    with _request(selection, offset, timeout) as response:
        status = response.status
        encoding = response.headers.get('Content-Encoding', 'identity').lower()
        _ensure(encoding == 'identity', 'STREAM_ENCODING_UNSUPPORTED')
        if status == 200:
            start, expected = 0, selection.length
            mode = 'wb'
            disposition = 'RESTARTED' if offset else 'COPIED'
        elif status == 206:
            match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range', ''))
            _ensure(match is not None, 'CONTENT_RANGE_INVALID')
            start, end, total = map(int, match.groups())
            _ensure(start == offset and start <= end < total == selection.length, 'CONTENT_RANGE_INVALID')
            expected = end - start + 1
            mode = 'ab' if offset else 'wb'
            disposition = 'RESUMED' if offset else 'COPIED'
        else:
            raise LocalInputError('STREAM_STATUS_INVALID')
        length = response.headers.get('Content-Length')
        _ensure(length is None or (length.isdecimal() and int(length) == expected), 'RESPONSE_LENGTH_INVALID')
        received = 0
        with part.open(mode) as output:
            try:
                while received < expected:
                    block = response.read(min(64 * 1024, expected - received))
                    if not block:
                        break
                    output.write(block)
                    received += len(block)
                _ensure(received == expected, 'STREAM_INTERRUPTED')
                _ensure(not response.read(1), 'RESPONSE_LENGTH_INVALID')
            except IncompleteRead as exc:
                if received + len(exc.partial) <= expected:
                    output.write(exc.partial)
                raise LocalInputError('STREAM_INTERRUPTED') from None
            except (OSError, TimeoutError):
                raise LocalInputError('STREAM_INTERRUPTED') from None
            finally:
                output.flush()
                os.fsync(output.fileno())
    _ensure(part.stat().st_size == selection.length, 'STREAM_INTERRUPTED')
    os.replace(part, dest)
    return _finish(dest, identity, disposition, selection.length)
