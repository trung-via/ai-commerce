"""Loopback-owned bytes only: no media service, provider, discovery or real TV."""
from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest

from ai_commerce.scene_dub.local_input import LocalInputError, SelectedLibraryStream, materialize_local_input

DATA = bytes(range(256)) * 1024


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        state = self.server
        range_header = self.headers.get('Range')
        state.requests.append(range_header)
        if state.behavior == 'redirect':
            self.send_response(302)
            self.send_header('Location', 'http://127.0.0.1:1/never')
            self.end_headers()
            return
        start = int(range_header[6:-1]) if range_header and state.behavior != 'ignore' else 0
        self.send_response(206 if start else 200)
        if start:
            advertised = start + 1 if state.behavior == 'bad_range' else start
            self.send_header('Content-Range', f'bytes {advertised}-{len(DATA)-1}/{len(DATA)}')
        data = DATA[start:]
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        if state.behavior == 'interrupt':
            self.wfile.write(data[:100000]); self.wfile.flush(); self.close_connection = True
        else:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass


class LocalInputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache = self.root / 'cache'
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
        self.server.requests = []
        self.server.behavior = 'normal'
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.handle = SelectedLibraryStream('profile', 'fixture-id', 1, len(DATA), 'same.mp4',
            f'http://127.0.0.1:{self.server.server_port}/selected?token=memory-only', (('Authorization', 'secret'),))

    def read(self, handle=None):
        return materialize_local_input(handle or self.handle, self.cache, timeout=3)

    def test_local_existing_and_selected_local_reuse(self):
        local = self.root / 'test.mp4'; local.write_bytes(DATA)
        x = materialize_local_input(local)
        self.assertEqual(x.path, local.resolve())
        self.assertEqual(x.disposition, 'EXISTING_LOCAL')
        self.assertEqual(x.source_id, sha256(DATA).hexdigest())
        y = self.read(replace(self.handle, existing_local_file=local))
        self.assertEqual(y.disposition, 'EXISTING_LIBRARY_LOCAL')
        self.assertEqual(y.content_sha256, x.content_sha256)
        self.assertEqual(self.server.requests, [])
        self.assertFalse(self.cache.exists())

    def test_interrupted_then_range_resumes_atomically(self):
        self.server.behavior = 'interrupt'
        with self.assertRaisesRegex(LocalInputError, 'STREAM_INTERRUPTED'):
            self.read()
        parts = list(self.cache.glob('*.part')); self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].read_bytes(), DATA[:100000])
        self.assertEqual(list(self.cache.glob('*.mp4')), [])
        self.server.behavior = 'normal'
        y = self.read()
        self.assertEqual(y.disposition, 'RESUMED')
        self.assertEqual(y.path.read_bytes(), DATA)
        self.assertFalse(parts[0].exists())
        self.assertEqual(self.server.requests, [None, 'bytes=100000-'])
        # Cache reuse never contacts the server; changed ephemeral token irrelevant.
        later = self.read(replace(self.handle, url=self.handle.url + '2'))
        self.assertEqual(later.source_id, y.source_id)
        self.assertEqual(later.path, y.path)
        self.assertEqual(later.content_sha256, y.content_sha256)
        self.assertEqual(later.disposition, 'REUSED_CACHE')
        self.assertEqual(self.server.requests, [None, 'bytes=100000-'])
        self.assertNotIn('secret', repr(self.handle) + repr(y.receipt()))
        self.assertNotIn('127.0.0.1', repr(y.receipt()))
        self.assertNotIn('token', repr(y.receipt()) + str(y.path))

    def test_range_ignored_restarts_without_append(self):
        self.server.behavior = 'interrupt'
        with self.assertRaises(LocalInputError): self.read()
        self.server.behavior = 'ignore'
        y = self.read()
        self.assertEqual(y.disposition, 'RESTARTED')
        self.assertEqual(y.path.read_bytes(), DATA)
        self.assertEqual(self.server.requests, [None, 'bytes=100000-'])

    def test_same_name_distinct_indices_and_items(self):
        x = self.read()
        y = self.read(replace(self.handle, file_index=2))
        z = self.read(replace(self.handle, item_id='fixture-other'))
        self.assertEqual(len({x.source_id, y.source_id, z.source_id}), 3)
        self.assertEqual(len({x.path, y.path, z.path}), 3)
        self.assertEqual(x.content_sha256, y.content_sha256)

    def test_invalid_range_preserves_existing_part_and_no_redirect(self):
        self.server.behavior = 'interrupt'
        with self.assertRaises(LocalInputError): self.read()
        part = next(self.cache.glob('*.part')); original = part.read_bytes()
        self.server.behavior = 'bad_range'
        with self.assertRaisesRegex(LocalInputError, 'CONTENT_RANGE_INVALID'): self.read()
        self.assertEqual(part.read_bytes(), original)
        self.server.behavior = 'redirect'
        with self.assertRaisesRegex(LocalInputError, 'LOCAL_STREAM_UNAVAILABLE'): self.read()
        self.assertEqual(part.read_bytes(), original)
        self.assertEqual(list(self.cache.glob('*.mp4')), [])
        # Foreign URL rejected without ever contacting it.
        with self.assertRaisesRegex(LocalInputError, 'LOCAL_STREAM_ONLY'):
            self.read(replace(self.handle, item_id='other', url='https://example.invalid/a'))


if __name__ == '__main__':
    unittest.main()
