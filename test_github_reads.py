"""GitHub REST response and quota replay without live credentials."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import frontier_collector as collector
import frontier_sources as sources
from frontier import get, journal, put
import lifecycle_publish as publish


class RestResponse(unittest.TestCase):
    def read(self, status, headers=b'', body=b'{}', *, sep=b'\r\n', code=1):
        raw = sep.join((f'HTTP/2.0 {status}'.encode(), *headers.splitlines(), b'', body))
        with (patch.object(publish, '_tool', return_value='/fixed/gh'),
              patch.object(publish, '_network_env', return_value={}),
              patch.object(publish, '_exec', return_value=(code, raw, b''))):
            return sources._pr_get('/pulls/42/files?per_page=2', time.monotonic() + 2)

    def test_decode_auth_response_and_dont_accept_error_status(self):
        body = b'[{"sha":"7ac"}]'
        self.assertEqual(self.read('200 OK', body=body, code=0), [{'sha': '7ac'}])
        with self.assertRaises(sources._PRFailure):
            self.read('404 Not Found', body=body, sep=b'\n', code=0)
        with self.assertRaises(sources._PRFailure):
            self.read('200 OK', body=b' ' * (sources.PR_BYTES + 1), code=0)

    def test_exhausted_and_secondary_quota_are_not_permission_failures(self):
        with patch.object(sources.time, 'time', return_value=1000):
            for status, headers, message, expected in (
                ('403 Forbidden', b'X-RateLimit-Remaining: 0\nX-RateLimit-Reset: 2345', b'{}', (True, 2345)),
                ('429 Too Many Requests', b'Retry-After: 45', b'{}', (True, 1045)),
                ('403 Forbidden', b'', b'{"message":"You have exceeded a secondary rate limit"}', (True, None)),
                ('403 Forbidden', b'X-RateLimit-Remaining: 40', b'{"message":"Resource not accessible"}', (False, None)),
            ):
                with self.subTest(status=status, headers=headers), self.assertRaises(sources._PRFailure) as failure:
                    self.read(status, headers, message)
                self.assertEqual((failure.exception.throttled, failure.exception.retry_at), expected)

    def test_invalid_route_has_no_authenticated_transport(self):
        with patch.object(publish, '_exec') as execute:
            for endpoint in ('//private/repo', '/../unrelated', '/pulls?per_page=2\nuser', '/%2Finvalid'):
                with self.subTest(endpoint=endpoint), self.assertRaises(sources._PRFailure):
                    sources._pr_get(endpoint, time.monotonic() + 2)
            execute.assert_not_called()


class CollectorMigration(unittest.TestCase):
    def test_anonymous_hold_does_not_delay_first_authenticated_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with journal(root, write=True) as db:
                put(db, 'advisory_source', {'attempt': 900, 'retry_at': 5000, 'status': 'unavailable'})
                put(db, 'hub_source', {'attempt': 1000})
            with (patch.object(collector.time, 'time', return_value=1000),
                  patch.object(collector, '_collect_accepted', return_value={'status': 'current'}),
                  patch.object(sources, 'pr_snapshot', return_value=([], {'retry_at': 2000})) as sample):
                collector.scan(root)
                collector.scan(root)
                sample.assert_called_once()
            with journal(root) as db:
                self.assertEqual(get(db, 'advisory_source'), {'attempt': 1000, 'retry_at': 2000, 'transport': 'gh'})
