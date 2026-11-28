"""Independent controller test: real retained Git/SQLite and sole desk queue, no remote writes."""
from concurrent.futures import Future, ThreadPoolExecutor
from hashlib import sha1, sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import desk
from desk_observer import capture_board
from frontier import journal, put
from frontier_catalog import ACCEPTED_REF
from frontier_collector import observe
import named_intent
import proof_recovery as controller
import opportunity_feed as feed
import test_desk
from test_desk import receipt, reply
from test_checked_pool import producer_gate
from test_opportunity_worker import SESSION, capsule, write_native_transcript


class DeskHandoff(unittest.TestCase):
    def setUp(self):
        self.desk = test_desk.DeskCommands()
        self.desk.setUp()
        self.addCleanup(self.desk.doCleanups)
        self.work = self.desk.work
        self.enterContext(patch.object(desk.upstream, 'refresh', desk.upstream.accepted))
        _, self.git = self.desk.proof_repo()
        self.git('commit', '--allow-empty', '-qm', 'accepted')
        self.pin = self.git('rev-parse', 'HEAD')
        self.git('update-ref', 'refs/remotes/upstream/main', self.pin)
        self.gap = 'L-meta-7'
        self.digest = sha256(b'True').hexdigest()
        self.key = '7' * 64

    def test_checked_handoff_is_exact_once_and_copies_only_matching_generation(self):
        import checked_pool

        self.enterContext(producer_gate(self.work))
        old = receipt(7)
        del old['shard'], old['shards']
        posted = old['gap']
        self.desk.cmd('next', response=reply(old))
        self.desk.cmd('release', self.gap, 'out_of_time', response=reply({'released': self.gap, 'reason': 'out_of_time'}))
        self.desk.cmd('arm')
        stage = self.work / 'verify' / 'checked'
        stage.mkdir(parents=True, mode=0o700)
        attempt = stage / 'attempt.checked'
        path = attempt / 'tree' / posted['file']
        path.parent.mkdir(parents=True)
        source = b'theorem PEqualNP.Outside.L_meta_7 : True := by trivial\n'
        path.write_bytes(source)
        path.chmod(0o600)
        self.desk.file('verify/checked/attempt.checked/checker-receipt.json', {'gap': posted})
        manifest = self.desk.file('verify/checked/publisher-ready.json', {'attempt': attempt.name, 'ready': {
            'ready_at': '2025-01-01T00:00:00+00:00', 'base': self.pin, 'gap': self.gap, 'mode': 'check',
            'verifier': self.pin, 'path': posted['file'], 'git_blob': sha1(b'blob %d\0' % len(source) + source).hexdigest(),
            'statement_sha256': self.digest, 'validation': 'pinned-build'}})
        path.write_bytes(source + b'\n')
        with self.assertRaises(named_intent.NotAdmissible):
            checked_pool.offer(self.work, self.key, self.gap, self.digest, stage, sha256(source).hexdigest(),
                               now=self.desk.now)
        self.assertIsNone(self.desk.status()['intake_target'])
        path.write_bytes(source)
        checked_pool.offer(self.work, self.key, self.gap, self.digest, stage, sha256(source).hexdigest(),
                           now=self.desk.now)
        checked_pool.observe(self.work, {self.gap: True}, self.desk.now)
        self.assertIsNone(self.desk.status()['intake_target'])
        self.desk.advance()
        new_id = str(UUID(int=77))
        offered = old | {'lease': old['lease'] | {'id': new_id, 'renew': f'/desk/beat?lease={new_id}'}}
        now, params = self.desk.now, {'handle': desk.HANDLE}
        with patch.object(desk.upstream, 'available', return_value=False):
            self.desk.run_schedule(jumps=[now + 15], requests=[
                (now, 'next', params, reply({'gap': None})),
                (now + 15, 'next', params | {'gap': self.gap, 'have': 'proof'}, reply(offered)),
            ])
        artifact, = checked_pool.status(self.work)['artifacts']
        self.assertEqual(artifact['key'], self.key)
        self.assertEqual([attempt['state'] for attempt in artifact['attempts']], ['granted'])
        checked_pool.offer(self.work, self.key, self.gap, self.digest, stage, sha256(source).hexdigest(),
                           now=self.desk.now)
        self.assertIsNone(self.desk.status()['intake_target'])
        scratch = self.work / 'scratch'
        scratch.mkdir()
        self.assertIsNone(named_intent.for_grant(self.work, posted, old['lease']['id'], scratch))
        self.assertIsNone(named_intent.for_grant(self.work, posted | {'statement': 'False'}, new_id, scratch))
        self.assertIsNone(named_intent.for_grant(self.work, posted | {'imports': ['Mathlib']}, new_id, scratch))
        self.assertFalse(list(scratch.iterdir()))
        # Even a separately attested build is not the bytes selected for this request.
        pinned = json.loads(manifest.read_bytes())
        changed = source + b'\n'
        path.write_bytes(changed)
        replacement = pinned['ready'] | {'git_blob': sha1(b'blob %d\0' % len(changed) + changed).hexdigest()}
        manifest.write_text(json.dumps(pinned | {'ready': replacement}))
        self.assertIsNone(named_intent.for_grant(self.work, posted, new_id, scratch))
        self.assertFalse(list(scratch.iterdir()))
        path.write_bytes(source)
        manifest.write_text(json.dumps(pinned))
        self.assertIn('--proof-of', named_intent.for_grant(self.work, posted, new_id, scratch) or '')
        self.assertEqual((scratch / path.name).read_bytes(), source)

    def test_method_finding_never_requests_intake_and_only_matches_pinned_donor(self):
        from unittest.mock import Mock

        directory = self.work / named_intent.STATE_DIRECTORY
        directory.mkdir()
        database = directory / 'research.sqlite3'
        db = self.enterContext(controller.connect(database))
        db.executescript(controller.SCHEMA)
        donor = desk._proof_path('L-meta-8')
        path = self.work / 'proofs' / donor
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('theorem donor : True := by trivial\n')
        self.git('add', donor)
        self.git('commit', '-qm', 'accepted donor')
        pin = self.git('rev-parse', 'HEAD')
        blob = self.git('rev-parse', f'HEAD:{donor}')
        capsule = {'gap': self.gap, 'statement_sha256': self.digest, 'donor_blobs': {donor: blob},
                   'evidence': {'donor_blob': blob}}
        key = controller.key_for(capsule)
        with db:
            feed._offer(db, self.gap, 'accepted-transfer', blob, pin, {})
            obs = db.execute('SELECT id FROM observation').fetchone()[0]
            db.execute('INSERT INTO research VALUES(?,?,?, ?,NULL)', (key, obs, 'model', json.dumps(capsule)))
        attempt = Future()
        attempt.set_result({'decision': 'route', 'approach': 'transport the checked identity', 'donor_path': donor})
        ctl = controller.Controller(db, database, self.work, directory, directory, None, Mock())
        ctl.active[attempt] = ('model', key, self.gap, 1)
        ctl._collect(True)
        self.assertIsNone(self.desk.status()['intake_target'])
        posted = receipt(7)['gap']
        self.assertIn('checked identity', named_intent.finding(self.work, posted, pin) or '')
        self.assertIsNone(named_intent.finding(self.work, posted | {'statement': 'False'}, pin))
        self.assertIsNone(named_intent.finding(self.work, posted, self.pin))


class EventIntake(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.collection = self.root / 'collection'
        self.collection.mkdir()
        self.tree = self.root / 'tree'
        subprocess.run(['git', 'init', '-q', str(self.tree)], check=True)
        (self.collection / 'main.git').symlink_to(self.tree / '.git', target_is_directory=True)
        self.git('commit', '--allow-empty', '-qm', 'initial')
        self.pin = self.git('rev-parse', 'HEAD').strip()
        self.git('update-ref', ACCEPTED_REF, self.pin)
        self.db_path = self.root / 'research.sqlite3'
        self.db = self.enterContext(controller.connect(self.db_path))
        self.db.executescript(controller.SCHEMA)
        with journal(self.collection, write=True) as db:
            put(db, 'accepted_tip', self.pin)
        self.board(1)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.tree, '-c', 'user.name=Fixture',
                '-c', 'user.email=fixture@example.org', *args], text=True)

    def board(self, points, gap='L-meta-1'):
        raw = json.dumps({'updated_at': '2026-11-28T01:00:00Z', 'open_gaps': 1, 'gaps': [
            {'id': gap, 'kind': 'prove', 'level': 'hard', 'title': 'Monotone cofactor bound',
             'points': points, 'held': points % 2}]}).encode()
        capture_board(self.collection, lambda: raw)

    def test_new_opening_uses_accepted_donor_but_holder_or_points_changes_do_not_relaunch(self):
        self.assertTrue(feed.sync(self.db, self.collection))
        self.board(2)
        self.assertTrue(feed.sync(self.db, self.collection))
        self.assertEqual(self.db.execute('SELECT count(*) FROM observation').fetchone()[0], 0)
        name = desk._proof_path('L-meta-2')
        path = self.tree / name
        path.parent.mkdir(parents=True)
        path.write_text('theorem PEqualNP.Outside.L_meta_2 (x : Nat) : Monotone.cofactor x := by\n  trivial\n')
        self.git('add', name)
        self.git('commit', '-qm', 'accept donor')
        pin = self.git('rev-parse', 'HEAD').strip()
        blob = self.git('rev-parse', f'{pin}:{name}').strip()
        self.git('update-ref', ACCEPTED_REF, pin)
        with journal(self.collection, write=True) as db:
            put(db, 'accepted_tip', pin)
            observe(db, 'accepted', name, name, {'tip': pin, 'blob': blob}, 100)
        self.assertTrue(feed.sync(self.db, self.collection))
        row = self.db.execute('SELECT gap,kind,pin FROM observation').fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(tuple(row), ('L-meta-1', 'accepted-transfer', pin))
        self.board(3)
        self.assertTrue(feed.sync(self.db, self.collection))
        self.assertEqual(self.db.execute('SELECT count(*) FROM observation').fetchone()[0], 1)
        donors = feed.donors(self.db_path, self.collection / 'main.git', pin, 'L-meta-1', 'Monotone.cofactor 42')
        self.assertEqual([d['blob'] for d in donors], [blob])
        self.board(3, gap='L-meta-3')
        self.assertTrue(feed.sync(self.db, self.collection))
        self.assertEqual([tuple(row) for row in self.db.execute('SELECT gap,pin FROM observation ORDER BY id')],
                         [('L-meta-1', pin), ('L-meta-3', pin)])

    def test_retained_authenticated_reset_survives_but_anonymous_reset_does_not_transfer(self):
        self.assertTrue(feed.sync(self.db, self.collection))
        with self.db:
            feed.mark(self.db, 'github_retry_at', '5000')
        with journal(self.collection, write=True) as db:
            put(db, 'advisory_source', {'retry_at': 5000})
        self.assertTrue(feed.sync(self.db, self.collection))
        self.assertIsNone(controller.github_wait(self.db, 1199))
        self.assertEqual(feed.setting(self.db, 'github_retry_at'), '5000')
        with journal(self.collection, write=True) as db:
            put(db, 'advisory_source', {'retry_at': 1200, 'transport': 'gh'})
        self.assertTrue(feed.sync(self.db, self.collection))
        self.assertEqual(controller.github_wait(self.db, 1199), 1200)
        self.assertIsNone(controller.github_wait(self.db, 1200))


class SlotDispatch(unittest.TestCase):
    def test_policy_swap_pins_overlapping_studies_and_rejects_malformed_updates(self):
        class Executor:
            # Leave A inside workspace preparation; other workers run on this thread.
            def submit(self, fn, payload, directory, **kwargs):
                if directory.name == a_key:
                    return first_worker.submit(fn, payload, directory, **kwargs)
                job = Future()
                job.set_result(fn(payload, directory, **kwargs))
                return job

        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=1) as first_worker:
            work = Path(tmp)
            state = work / named_intent.STATE_DIRECTORY
            attempts = state / 'attempts'
            attempts.mkdir(parents=True)
            path = state / 'research.sqlite3'
            entered, release = Event(), Event()
            seen = {}
            a_key = controller.key_for(capsule())
            a_raw = b'{"version":1,"guidance":"Prefer A."}\n'
            b_raw = b'{"version":1,"guidance":"Prefer B.\\nRecord the first blocker."}\n'

            def prepare(_work, _pin, attempt):
                if attempt.name == a_key:
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError('A was not allowed to continue')

            def run(_cmd, _env, cwd, data, _cancel):
                guidance, payload = data.split(b'\n', 1)
                self.assertNotIn(b'@', payload)
                attempt = cwd.parent
                seen[attempt.name] = json.loads(guidance)
                launch = json.loads((attempt / 'opportunity-launch.json').read_text())
                self.assertEqual(launch['capsule_sha256'], sha256(payload).hexdigest())
                digest = write_native_transcript(cwd / 'research.jsonl')
                (attempt / controller.worker.SESSION_RECEIPT).write_text(json.dumps({
                    'session_id': SESSION, 'model': controller.worker.MODEL, 'active_tools': ['proof_shell'],
                    'transcript_sha256': digest,
                }))
                return b'{"decision":"skip","premise":"Offline fixture.","approach":"","donor_path":""}'

            with (controller.connect(path) as db, patch.object(controller.worker.opportunity_workspace, 'prepare', prepare),
                  patch.object(controller.worker, '_command', return_value=([], {})),
                  patch.object(controller.worker, '_run', run),
                  patch.object(controller, 'emit') as emit):
                db.executescript(controller.SCHEMA)
                ctl = controller.Controller(db, path, work, work, attempts, Executor(), Mock())

                def replace(raw):
                    pending = ctl.policy_path.with_suffix('.new')
                    pending.write_bytes(raw)
                    pending.replace(ctl.policy_path)

                def start(n, *, cause=None):
                    value = capsule() | {'gap': f'L-meta-{n}'}
                    with db:
                        feed._offer(db, value['gap'], 'accepted-transfer', cause or str(n), 'a' * 40, {})
                    row = db.execute('SELECT * FROM observation ORDER BY id DESC LIMIT 1').fetchone()
                    before = set(ctl.active)
                    ctl._prepare(row, value)
                    new = set(ctl.active) - before
                    return (new.pop(), controller.key_for(value)) if new else None

                def observed(job, key, raw, guidance):
                    job.result(timeout=5)
                    self.assertEqual(seen[key], guidance)
                    launch = json.loads((attempts / key / 'opportunity-launch.json').read_text())
                    self.assertEqual(launch['policy_revision'], sha256(raw).hexdigest())
                    ctl._collect(True)

                with patch.object(ctl, 'viewing', return_value=True):
                    replace(a_raw)
                    first, key = start(1)
                    try:
                        self.assertTrue(entered.wait(5))
                        replace(b_raw)
                        observed(*start(2), b_raw, 'Prefer B.\nRecord the first blocker.')
                        self.assertFalse(first.done())
                        replace(b'{"version":1,"guidance":"Other","guidance":"Duplicate"}')
                        observed(*start(3), b_raw, 'Prefer B.\nRecord the first blocker.')
                        self.assertIn(first, ctl.active)
                        replace(a_raw)
                        observed(*start(4), a_raw, 'Prefer A.')
                        self.assertIsNone(start(2, cause='same-material-evidence'))
                        self.assertEqual(db.execute("SELECT phase FROM observation ORDER BY id DESC LIMIT 1").fetchone()[0],
                                         'duplicate')
                    finally:
                        release.set()
                    observed(first, key, a_raw, 'Prefer A.')
                rejects = [call.kwargs for call in emit.call_args_list if call.args == ('attention',)]
                self.assertEqual(rejects, [{'problem': 'research-policy-rejected',
                                            'policy_revision': sha256(b_raw).hexdigest()}])

    def test_one_completion_refills_only_its_slot_without_waiting_for_other_jobs(self):
        class Executor:
            def submit(self, fn, *args):
                return Future()

        class NoModelWake:
            def completed(self, future):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            path = work / 'research.sqlite3'
            with controller.connect(path) as db:
                db.executescript(controller.SCHEMA)
                with db:
                    for n in range(1, 6):
                        feed._offer(db, f'L-meta-{n}', 'accepted-transfer', str(n), 'a' * 40, {})
                ctl = controller.Controller(db, path, work, work, work, Executor(), NoModelWake())
                with patch.object(ctl, 'viewing', return_value=True):
                    ctl._fill()
                    before = set(ctl.active)
                    self.assertEqual({active[2] for active in ctl.active.values()}, {'L-meta-1', 'L-meta-2', 'L-meta-3'})
                    next(iter(ctl.active)).set_result(None)
                    ctl._collect(True)
                    ctl._fill()
                    self.assertEqual({active[2] for active in ctl.active.values()}, {'L-meta-2', 'L-meta-3', 'L-meta-4'})
                    self.assertEqual(len(set(ctl.active).intersection(before)), 2)

    def test_busy_desk_stop_read_keeps_work_pending_and_rechecks_the_latch(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / 'desk').mkdir()
            state = work / 'desk' / 'state.sqlite3'
            path = work / 'research.sqlite3'
            with journal(work, write=True):
                pass
            with controller.connect(path) as db, controller.connect(state) as writer:
                db.executescript(controller.SCHEMA)
                with db:
                    feed._offer(db, 'L-meta-042', 'accepted-transfer', 'a', 'b' * 40, {})
                    row = db.execute('SELECT * FROM observation').fetchone()
                    db.execute("UPDATE observation SET phase='screening' WHERE id=?", (row['id'],))
                ctl = controller.Controller(db, path, work, work, work, None, None)
                future = Future()
                ctl.active[future] = ('screening', row, row['gap'], None)

                writer.execute(desk._STOP_TABLE)
                writer.execute('BEGIN EXCLUSIVE')
                connect = sqlite3.connect
                with patch.object(sqlite3, 'connect', side_effect=lambda *a, **kw: connect(*a, **kw, timeout=0)):
                    self.assertEqual(ctl.step(), 'desk-stop-read-busy')
                self.assertIn(future, ctl.active)
                self.assertFalse(ctl.cancel.is_set())
                self.assertEqual(db.execute('SELECT phase FROM observation').fetchone()[0], 'screening')

                writer.execute('INSERT INTO upstream_stop(id,sha) VALUES(1,?)', ('c' * 40,))
                writer.commit()
                self.assertEqual(ctl.step(), 'held')
                self.assertTrue(ctl.cancel.is_set())
                self.assertEqual(db.execute('SELECT count(*) FROM research').fetchone()[0], 0)

    def test_nomination_expiry_avoids_idle_writes_and_recovers_from_real_reader_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            path = work / 'research.sqlite3'
            with controller.connect(path) as db, controller.connect(path) as reader:
                db.executescript(controller.SCHEMA)
                db.execute('PRAGMA busy_timeout=0')
                with db:
                    feed._offer(db, 'L-study-fixture', controller.nomination.KIND, 'a', 'b' * 40, {'expires': 10})
                reader.execute('BEGIN')
                reader.execute('SELECT count(*) FROM observation').fetchone()
                ctl = controller.Controller(db, path, work, work, work, None, None)
                running = Future()
                ctl.active[running] = ('model', 'running', 'L-meta-42', None)

                with (patch.object(controller.desk, '_guard_stop'),
                      patch.object(feed, 'sync', return_value=False),
                      patch.object(controller.checked_pool, 'status', return_value={'artifacts': []}),
                      patch.object(controller.time, 'time', return_value=9) as clock):
                    self.assertEqual(ctl.step(), 'held')  # Do not attempt a no-op expiry COMMIT.
                    clock.return_value = 10
                    self.assertEqual(ctl.step(), 'research-expiry-deferred')
                    self.assertFalse(db.in_transaction)
                    self.assertIn(running, ctl.active)
                    self.assertEqual(reader.execute('SELECT phase FROM observation').fetchone()[0], 'new')
                    reader.rollback()
                    self.assertEqual(ctl.step(), 'held')
                    self.assertEqual(db.execute('SELECT phase FROM observation').fetchone()[0], 'expired')
                    self.assertIn(running, ctl.active)
                    self.assertEqual(db.execute('SELECT count(*) FROM research').fetchone()[0], 0)

    def test_checked_pool_projection_defers_a_real_hot_desk_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / 'desk').mkdir()
            state = work / 'desk' / 'state.sqlite3'
            path = work / 'research.sqlite3'
            with controller.connect(state) as writer, writer:
                writer.execute('CREATE TABLE scratch(blob BLOB)')
                writer.executemany('INSERT INTO scratch VALUES (zeroblob(4096))', [()] * 32)
            with controller.connect(path) as db:
                db.executescript(controller.SCHEMA)
                with db:
                    feed._offer(db, 'L-meta-042', 'accepted-transfer', 'a', 'b' * 40, {})
                ctl = controller.Controller(db, path, work, work, work, None, None)
                running = Future()
                ctl.active[running] = ('model', 'running', 'L-meta-043', None)

                def orphaned_write(*_args, **_kwargs):
                    subprocess.run([sys.executable, '-c',
                        "import os,sqlite3,sys\n"
                        "c=sqlite3.connect(sys.argv[1]); c.execute('PRAGMA cache_size=2')\n"
                        "c.execute('BEGIN IMMEDIATE'); c.execute('UPDATE scratch SET blob=?', (b'x'*4096,))\n"
                        "os._exit(0)", str(state)], check=True)
                    return True

                project = ctl._project

                def project_then_orphan():
                    project()
                    orphaned_write()

                for target, method, interrupt in ((feed, 'sync', orphaned_write),
                                                  (ctl, '_project', project_then_orphan)):
                    with self.subTest(read=method):
                        with (patch.object(feed, 'sync', return_value=True),
                              patch.object(target, method, side_effect=interrupt)):
                            self.assertEqual(ctl.step(), 'desk-projection-read-deferred')
                        self.assertIn(running, ctl.active)
                        self.assertFalse(ctl.cancel.is_set())
                        self.assertEqual(db.execute('SELECT phase FROM observation').fetchone()[0], 'new')
                        with controller.connect(state) as writer:
                            self.assertEqual(writer.execute(
                                'SELECT count(*) FROM scratch WHERE blob=zeroblob(4096)').fetchone()[0], 32)
                with patch.object(feed, 'sync', return_value=False):
                    self.assertEqual(ctl.step(), 'held')

    def test_failed_statement_screen_reports_only_redacted_transport_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            path = work / 'research.sqlite3'
            with controller.connect(path) as db:
                db.executescript(controller.SCHEMA)
                gap = 'L-meta-042'
                with db:
                    feed._offer(db, gap, 'accepted-transfer', 'a', 'b' * 40, {})
                    row = db.execute("SELECT * FROM observation").fetchone()
                    db.execute("UPDATE observation SET phase='screening' WHERE id=?", (row['id'],))
                future = Future()
                ctl = controller.Controller(db, path, work, work, work, None, None)
                ctl.active[future] = ('screening', row, gap, None)
                response = subprocess.CompletedProcess([], 22, b'raw body\n404', b'raw transport failure')
                with patch.object(subprocess, 'run', return_value=response):
                    try:
                        controller.screen(path, work, row)
                    except controller.evidence.EvidenceUnavailable as exc:
                        future.set_exception(exc)
                self.assertTrue(future.done())
                with patch.object(controller, 'emit') as alert:
                    ctl._collect(True)
                alert.assert_called_once_with('attention', gap=gap, attempt=row['id'],
                                              problem='statement-fetch', fetch_stage='head',
                                              fetch_reason='http-status', http_status=404)
                self.assertEqual(db.execute('SELECT phase FROM observation').fetchone()[0], 'failed')
                self.assertEqual(db.execute('SELECT count(*) FROM research').fetchone()[0], 0)

    def test_throttled_checker_screen_is_retained_but_other_sources_keep_launching(self):
        class Executor:
            def submit(self, fn, *args):
                return Future()

        class NoModelWake:
            def completed(self, future):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            path = work / 'research.sqlite3'
            with controller.connect(path) as db, patch.object(controller.time, 'time', return_value=100):
                db.executescript(controller.SCHEMA)
                with db:
                    feed._offer(db, 'L-meta-1', 'checker-fault', 'a', 'a' * 40, {})
                ctl = controller.Controller(db, path, work, work, work, Executor(), NoModelWake())
                with patch.object(ctl, 'viewing', return_value=True):
                    ctl._fill()
                    next(iter(ctl.active)).set_exception(controller.evidence.EvidenceThrottled(200))
                    ctl._collect(True)
                    with db:
                        feed._offer(db, 'L-meta-2', 'accepted-transfer', 'b', 'a' * 40, {})
                    ctl._fill()
                    self.assertEqual({active[2] for active in ctl.active.values()}, {'L-meta-2'})
                    self.assertEqual(db.execute('SELECT phase FROM observation WHERE id=1').fetchone()[0], 'new')
                self.assertEqual(controller.github_wait(db, 199), 200)
                self.assertIsNone(controller.github_wait(db, 200))
