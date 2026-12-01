import functools
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import desk
import own_publication as guard
import test_dispatch_sweep as dispatch_tests
import test_lifecycle as lifecycle_tests

SOURCE = lifecycle_tests.SOURCE
GAP = 'L-meta-42'
FILE = 'lean/PEqualNP/Outside/L_meta_42.lean'
HEAD = 'b' * 40
PIN = 'a' * 40
BLOB = sha1(b'blob %d\0' % len(SOURCE) + SOURCE).hexdigest()
DIGEST = sha256(SOURCE).hexdigest()
PR = 12345


def native_row():
    scope = dict(id=GAP, file=FILE, module='PEqualNP.Outside.L_meta_42', statement='True', imports=[],
                 kind='prove', level=None, shard_spec=None, prove=None)
    scope_hash = sha256(json.dumps(scope, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return dict(gap=GAP, scope=scope, scope_sha256=scope_hash, pin=PIN, source_sha256=DIGEST,
                commit_sha=HEAD, blob_sha=BLOB, pr=PR)


def native_index(path):
    path.write_text(json.dumps(dict(version=1, source='checkpointed native owner publication journal',
                                    publications=[native_row()])))
    return str(path)


def github(*, native=True, old_lease=None, edited=False, closed=False, foreign=False, unavailable=False):
    seen = []
    owner, fork, repo = guard.publish.OWNER, guard.publish.FORK, guard.publish.REPO
    branch = f'{GAP}-{(PIN if native else DIGEST)[:16]}'

    def get(route, *, deadline):
        seen.append(route)
        assert 0 < deadline <= guard.READ_SECONDS
        if unavailable:
            raise guard.inbox.ObservationError('fixture HTTP unavailable')
        if route.endswith('/files?per_page=2'):
            return [dict(filename=FILE, status='added', sha=BLOB)]
        assert route == f'pulls/{PR}'
        return dict(number=PR, html_url=f'https://github.com/{repo}/pull/{PR}',
                    user={'login': 'unrelated' if foreign else owner},
                    base={'repo': {'full_name': repo}, 'ref': 'main'},
                    head={'repo': {'full_name': fork}, 'ref': branch,
                          'sha': 'c' * 40 if edited and len(seen) > 1 else HEAD},
                    body=f'Lease: {old_lease}\n', changed_files=1,
                    state='closed' if closed else 'open', merged=False)
    return get, seen


class OwnPublicationTests(unittest.TestCase):
    def setUp(self):
        clean = os.environ.copy()
        clean.pop(guard.INDEX_ENV, None)
        env = patch.dict(os.environ, clean, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def dispatch_fixture(self):
        fixture = dispatch_tests.DispatchSweep()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def lifecycle_fixture(self):
        fixture = lifecycle_tests.Lifecycle()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_native_preparation_queues_only_the_exact_undispatched_reoffer(self):
        fixture = self.dispatch_fixture()
        lease = fixture.grant(1, kind='prove')
        fixture.arm()
        api, seen = github()
        with (patch.dict(os.environ, {guard.INDEX_ENV: native_index(fixture.work / 'native.json')}),
              patch.object(guard, 'find_open', functools.partial(guard.find_open, api=api)), fixture.sweep() as sweep):
            sweep.step()
            result = sweep.in_flight[lease].result(timeout=5)
            self.assertEqual((result['state'], result['pr'], result['head']), ('own-pr-queued', PR, HEAD))
            evidence = json.loads((Path(result['run']) / 'own-pr-preflight.json').read_text())
            self.assertEqual(evidence, dict(pr=PR, head=HEAD, path=FILE, blob=BLOB))
            fixture.drain(sweep)
        self.assertEqual(seen, [f'pulls/{PR}', f'pulls/{PR}/files?per_page=2', f'pulls/{PR}'])
        self.assertEqual(fixture.calls, [], 'no checkout or prepared lead needed')
        with desk._local_writer(fixture.work) as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT lease,reason FROM release_queue')],
                             [(lease, 'other')])
            self.assertIsNone(db.execute('SELECT 1 FROM dispatched').fetchone())
            self.assertIsNone(db.execute('SELECT 1 FROM request').fetchone())

    def test_current_omp_submitted_receipt_must_match_entire_supported_scope(self):
        fixture = self.lifecycle_fixture()
        lease, _, run, cap = fixture.issue()
        fixture.write_candidate(run)
        fixture.submit(cap)
        ready = dict(ready_at='2026-12-01T00:00:00+00:00', base=PIN, gap=GAP, mode='check', verifier=PIN,
                     path=FILE, git_blob=BLOB, statement_sha256=sha256(b'True').hexdigest())
        with desk._local_writer(fixture.work) as db:
            db.execute("UPDATE lead_job SET phase='submitted',reason='submitted',ready=?,commit_sha=?,pr=? WHERE lease=?",
                       (json.dumps(ready), HEAD, PR, lease))
            desk.close_lease(db, {'gap': GAP, 'lease': lease}, 'submitted')
        _, raw = fixture.grant(2, kind='prove', level='warmup')
        api, seen = github(native=False, old_lease=lease)
        self.assertEqual(guard.find_open(fixture.work, raw, api=api).head, HEAD)
        for changes in ({'statement': 'False'}, {'imports': ['PEqualNP.Defs']}, {'kind': 'refute'}):
            revised = json.loads(raw)
            revised['gap'].update(changes)
            self.assertIsNone(guard.find_open(fixture.work, json.dumps(revised), api=api))
        self.assertEqual(len(seen), 3, 'scope nonmatches must not query GitHub')

    def test_closed_foreign_changed_head_and_unavailable_are_distinct(self):
        fixture = self.lifecycle_fixture()
        _, raw = fixture.grant()
        with patch.dict(os.environ, {guard.INDEX_ENV: native_index(fixture.work / 'native.json')}):
            for flag in ('closed', 'foreign'):
                api, seen = github(**{flag: True})
                self.assertIsNone(guard.find_open(fixture.work, raw, api=api))
                self.assertEqual(seen, [f'pulls/{PR}'])
            for flag in ('edited', 'unavailable'):
                api, _ = github(**{flag: True})
                with self.assertRaises(guard.Unverified):
                    guard.find_open(fixture.work, raw, api=api)

    def test_prep_lookup_uncertainty_does_not_queue_or_consume_the_grant(self):
        fixture = self.dispatch_fixture()
        lease = fixture.grant(1)
        fixture.arm()
        api, _ = github(unavailable=True)
        with (patch.dict(os.environ, {guard.INDEX_ENV: native_index(fixture.work / 'native.json')}),
              patch.object(guard, 'find_open', functools.partial(guard.find_open, api=api)), fixture.sweep() as sweep):
            sweep.step()
            self.assertEqual(sweep.in_flight[lease].result(timeout=5)['state'], 'ready')
            fixture.drain(sweep)
        self.assertIsNone(fixture.status()['held'][0]['release'])

    def test_prepush_rechecks_and_never_reserves_a_second_fork_on_match_or_uncertainty(self):
        for unavailable in (False, True):
            with self.subTest(unavailable=unavailable):
                fixture = self.lifecycle_fixture()
                runner, calls, lease, cap = fixture.ready_runner(ready_only=True)
                api, _ = github(unavailable=unavailable)
                with (patch.dict(os.environ, {guard.INDEX_ENV: native_index(fixture.work / 'native.json')}),
                      patch.object(guard, 'find_open', functools.partial(guard.find_open, api=api))):
                    runner.advance(fixture.job())
                calls.make_commit.assert_not_called()
                calls.push.assert_not_called()
                row = fixture.query('SELECT phase,commit_sha,pr,source FROM lead_job WHERE lease=?', lease)[0]
                self.assertEqual(tuple(row), ('blocked' if unavailable else 'release', None, None, SOURCE))
                queue = fixture.query('SELECT reason FROM release_queue WHERE lease=?', lease)
                self.assertEqual([r[0] for r in queue], [] if unavailable else ['other'])
