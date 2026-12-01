"""No-egress tests: real local Git objects; only network commands intercepted."""

import fcntl
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import refresh_accepted_stop as controls


class StopRefresh(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.repo = self.work / 'proofs'
        self.repo.mkdir()
        self.root = self.work / 'accepted'
        self.root.mkdir(mode=0o700)
        self.marker = self.root / 'STOP'
        self.freshness = self.root / 'checked-at'
        self.git('init', '-q')
        self.git('config', 'user.email', 'fixture@example.test')
        self.git('config', 'user.name', 'Fixture')
        self.git('commit', '--allow-empty', '-qm', 'absent')
        self.clear = self.git('rev-parse', 'HEAD').strip()
        (self.repo / 'STOP').write_text('Opaque STOP fixture\n')
        self.git('add', 'STOP')
        self.git('commit', '-qm', 'present')
        self.stop = self.git('rev-parse', 'HEAD').strip()
        self.track(self.clear)
        self.remote = self.clear + b'\trefs/heads/main\n'
        self.fetch = self.stop
        self.requests = []
        real = controls._git

        def transport(base, *args, timeout):
            if 'ls-remote' in args and '--get-url' not in args:
                self.requests.append('head')
                if isinstance(self.remote, Exception):
                    raise self.remote
                return self.remote
            if 'fetch' in args:
                self.requests.append('fetch')
                if isinstance(self.fetch, Exception):
                    raise self.fetch
                self.track(self.fetch)
                return b''
            return real(base, *args, timeout=timeout)

        mocked = patch.object(controls, '_git', transport)
        mocked.start()
        self.addCleanup(mocked.stop)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.repo, *args], stderr=subprocess.PIPE)

    def track(self, oid):
        self.git('update-ref', controls.UPSTREAM_REF, oid.decode('ascii'))

    def assertProjection(self, oid=None):
        if oid is None:
            self.assertFalse(self.marker.exists())
        else:
            self.assertEqual(self.marker.read_bytes(), oid + b'\n')
            self.assertEqual(stat.S_IMODE(self.marker.stat().st_mode), 0o600)
        self.assertEqual(self.freshness.read_bytes(), b'')
        self.assertEqual(stat.S_IMODE(self.freshness.stat().st_mode), 0o600)
        self.assertEqual(set(self.root.iterdir()),
                         {self.freshness} if oid is None else {self.marker, self.freshness})

    def assertRefreshFails(self):
        with self.assertRaisesRegex(SystemExit, 'leaving STOP and freshness unchanged'):
            controls.main(self.work, self.root)

    def test_exact_unchanged_remote_uses_local_committed_tree_not_worktree(self):
        controls.main(self.work, self.root)
        self.assertProjection()
        self.track(self.stop)
        self.remote = self.stop + b'\trefs/heads/main\n'
        (self.repo / 'STOP').unlink()
        controls.main(self.work, self.root)
        self.assertProjection(self.stop)
        self.assertEqual(self.requests, ['head', 'head'])

    def test_changed_tip_fetches_and_checks_the_new_tree(self):
        self.remote = self.stop + b'\trefs/heads/main\n'
        controls.main(self.work, self.root)
        self.assertProjection(self.stop)
        self.assertEqual(self.requests, ['head', 'fetch'])

    def test_absent_local_object_uses_real_existing_fetch_path_not_remote_absence(self):
        self.git('update-ref', '-d', controls.UPSTREAM_REF)
        controls.main(self.work, self.root)
        self.assertProjection(self.stop)
        self.assertEqual(self.requests, ['fetch'])

    def test_different_ref_conflicting_lines_zero_and_timeout_fail_closed(self):
        for bad in (b'', self.clear + b'\trefs/heads/other\n', self.remote * 2,
                    b'0' * 40 + b'\trefs/heads/main\n', subprocess.TimeoutExpired('fixture', 15)):
            with self.subTest(bad=bad):
                self.remote = bad
                self.assertRefreshFails()
                self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(self.requests, ['head'] * 5)
        self.assertEqual(self.git('rev-parse', controls.UPSTREAM_REF).strip(), self.clear)

    def test_url_rewrite_and_fetch_lock_never_start_network(self):
        lock = self.work / 'upstream-fetch.lock'
        with lock.open('ab') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertRefreshFails()
        self.git('config', 'url.https://wrong.example/.insteadOf', controls.UPSTREAM)
        self.assertRefreshFails()
        self.assertEqual(self.requests, [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_writer_replaces_marker_then_attests_fresh_absence(self):
        self.track(self.stop)
        self.remote = self.stop + b'\trefs/heads/main\n'
        self.marker.write_bytes(b'old STOP\n')
        self.freshness.write_bytes(b'old freshness')
        before = self.freshness.stat()
        controls.main(self.work, self.root)
        self.assertProjection(self.stop)
        present = self.freshness.stat()
        self.assertNotEqual(present.st_ino, before.st_ino)
        self.track(self.clear)
        self.remote = self.clear + b'\trefs/heads/main\n'
        controls.main(self.work, self.root)
        self.assertProjection()
        self.assertNotEqual(self.freshness.stat().st_ino, present.st_ino)
        self.assertEqual(self.requests, ['head', 'head'])

    def test_failed_fetch_leaves_existing_stop_and_freshness_untouched(self):
        self.marker.write_bytes(b'original-stamp\n')
        self.freshness.touch()
        before = self.freshness.stat()
        self.remote = self.stop + b'\trefs/heads/main\n'
        self.fetch = subprocess.TimeoutExpired('fixture', 15)
        self.assertRefreshFails()
        self.assertEqual(self.marker.read_bytes(), b'original-stamp\n')
        after = self.freshness.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assertEqual(self.requests, ['head', 'fetch'])


if __name__ == '__main__':
    unittest.main()
