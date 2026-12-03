"""Exercise the real lease transfer and deadlines against a loopback HTTP desk."""
import argparse
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import desk
from test_desk import receipt


class LeaseTransport(unittest.TestCase):
    @contextmanager
    def endpoint(self, reply, token):
        calls = []
        popen = subprocess.Popen
        stopped = Event()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def respond(self):
                url = urlsplit(self.path)
                calls.append((self.command, url.path, parse_qs(url.query)))
                with suppress(OSError):
                    reply(self, stopped)

            do_GET = do_POST = respond

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
            thread.start()

            def start(command, **kwargs):
                self.assertEqual(command[:5], ['curl', '-q', '--proto', '=https', '--http1.1'])
                self.assertNotIn(token, ' '.join(command))
                self.assertNotIn(token, repr(kwargs['env']))
                return popen([*command[:3], '=http', *command[4:]], **kwargs)

            try:
                with (patch.object(desk, '_LEASE_ORIGIN', f'http://127.0.0.1:{server.server_port}'),
                      patch.object(desk.subprocess, 'Popen', side_effect=start)):
                    yield calls
            finally:
                stopped.set()
                server.shutdown()
                thread.join()

    def test_complete_replies_preserve_http_method_body_and_retry_header(self):
        body = b'{"lease":"bound"}\n'
        token = receipt(1)['lease']['id']

        def reply(handler, _stopped):
            handler.send_response(503 if handler.path.startswith('/desk/release?') else 200)
            handler.send_header('Retry-After', '7')
            handler.send_header('Content-Length', str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)

        with self.endpoint(reply, token) as calls:
            for action, params in [('beat', {'lease': token}), ('release', {'lease': token, 'reason': 'other'}),
                                   ('lease', {'id': token})]:
                status = 503 if action == 'release' else 200
                self.assertEqual(desk.send(action, params), desk.Reply(status, '7', body))
        self.assertEqual(calls, [
            ('POST', '/desk/beat', {'model': ['gpt-6.2-sol'], 'lease': [token]}),
            ('POST', '/desk/release', {'model': ['gpt-6.2-sol'], 'lease': [token], 'reason': ['other']}),
            ('GET', '/desk/lease', {'model': ['gpt-6.2-sol'], 'id': [token]}),
        ])

    def test_trickled_partial_throttle_keeps_release_pending_without_resend(self):
        token = receipt(1)['lease']['id']
        gap = 'L-meta-1'
        args = argparse.Namespace(command='release', gap=gap, reason='other', program=None)
        clock = lambda: 1_700_000_000.0
        authority = {'retired': [], 'not_before': 0}

        def trickle(handler, stopped):
            handler.send_response(429)
            handler.send_header('Content-Length', '200')
            handler.end_headers()
            for _ in range(200):
                handler.wfile.write(b' ')
                if stopped.wait(0.03):
                    return

        with tempfile.TemporaryDirectory() as folder, desk.writer(Path(folder)) as db:
            with db:
                db.execute('INSERT INTO lease(id,gap,expiry,receipt) VALUES(?,?,?,?)',
                           (token, gap, clock() + 600, b'{}'))
            with self.endpoint(trickle, token) as calls, patch.object(desk, 'REQUEST_TIMEOUT', 0.6):
                started = time.monotonic()
                with self.assertRaises(desk._UncertainRequest):
                    desk.dispatch(db, args, authority, clock, desk.send)
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(tuple(db.execute('SELECT received,status,body,outcome FROM request').fetchone()),
                                 (None, None, None, None))
                with self.assertRaisesRegex(desk.DeskError, 'target has an unresolved request'):
                    desk.dispatch(db, args, authority, clock, desk.send)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][:2], ('POST', '/desk/release'))

    def test_size_bound_applies_to_chunked_body(self):
        token = receipt(1)['lease']['id']

        def chunked(handler, _stopped):
            handler.send_response(200)
            handler.send_header('Transfer-Encoding', 'chunked')
            handler.end_headers()
            handler.wfile.write(b'80\r\n' + b'x' * 128 + b'\r\n0\r\n\r\n')

        with self.endpoint(chunked, token) as calls, patch.object(desk, '_LEASE_REPLY_LIMIT', 64):
            with self.assertRaisesRegex(OSError, 'desk response unavailable'):
                desk.send('lease', {'id': token})
        self.assertEqual(len(calls), 1)
