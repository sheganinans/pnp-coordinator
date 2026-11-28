"""Independent controller test: real retained Git/SQLite and sole desk queue, no remote writes."""
from concurrent.futures import Future
from hashlib import sha1, sha256
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

import desk
from desk_observer import capture_board
from frontier import journal, put
from frontier_catalog import ACCEPTED_REF
from frontier_collector import observe
import named_intent
import opportunity_controller as controller
import opportunity_feed as feed
import test_desk
from test_desk import receipt, reply


class DeskHandoff(unittest.TestCase):
    def setUp(self):
        self.desk = test_desk.DeskCommands()
        self.desk.setUp()
        self.addCleanup(self.desk.doCleanups)
        self.work = self.desk.work
        self.enterContext(patch.object(desk.upstream, 'refresh', desk.upstream.accepted))
        _, git = self.desk.proof_repo()
        git('commit', '--allow-empty', '-qm', 'accepted')
        self.pin = git('rev-parse', 'HEAD')
        git('update-ref', 'refs/remotes/upstream/main', self.pin)
        self.gap = 'L-meta-7'
        self.digest = sha256(b'True').hexdigest()
        self.key = '7' * 64

    def test_checked_handoff_is_exact_once_and_copies_only_matching_generation(self):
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
        self.desk.file('verify/checked/publisher-ready.json', {'attempt': attempt.name, 'ready': {
            'ready_at': '2025-01-01T00:00:00+00:00', 'base': self.pin, 'gap': self.gap, 'mode': 'check',
            'verifier': self.pin, 'path': posted['file'], 'git_blob': sha1(b'blob %d\0' % len(source) + source).hexdigest(),
            'statement_sha256': self.digest, 'validation': 'pinned-build'}})
        path.write_bytes(source + b'\n')
        with self.assertRaises(named_intent.NotAdmissible):
            named_intent.enqueue(self.work, self.key, self.gap, self.digest, {}, stage=stage)
        self.assertIsNone(self.desk.status()['intake_target'])
        path.write_bytes(source)
        self.assertTrue(named_intent.enqueue(self.work, self.key, self.gap, self.digest, {}, stage=stage))
        self.assertEqual((named_intent.project(self.work, self.key) or {}).get('state'), 'queued')
        self.desk.advance()
        new_id = str(UUID(int=77))
        offered = old | {'lease': old['lease'] | {'id': new_id, 'renew': f'/desk/beat?lease={new_id}'}}
        with patch.object(desk.upstream, 'available', return_value=False):
            self.desk.run_schedule(jumps=[], requests=[(self.desk.now, 'next',
                {'handle': desk.HANDLE, 'gap': self.gap, 'have': 'proof'}, reply(offered))])
        self.assertEqual((named_intent.project(self.work, self.key) or {}).get('state'), 'granted')
        self.assertTrue(named_intent.enqueue(self.work, self.key, self.gap, self.digest, {}, stage=stage))
        self.assertIsNone(self.desk.status()['intake_target'])
        scratch = self.work / 'scratch'
        scratch.mkdir()
        self.assertIsNone(named_intent.for_grant(self.work, posted, old['lease']['id'], scratch))
        self.assertIsNone(named_intent.for_grant(self.work, posted | {'statement': 'False'}, new_id, scratch))
        self.assertIsNone(named_intent.for_grant(self.work, posted | {'imports': ['Mathlib']}, new_id, scratch))
        self.assertFalse(list(scratch.iterdir()))
        self.assertIn('--proof-of', named_intent.for_grant(self.work, posted, new_id, scratch) or '')
        self.assertEqual((scratch / path.name).read_bytes(), source)

    def test_ordinary_no_offer_leaves_a_terminal_intent_and_never_requeues(self):
        self.desk.cmd('arm')
        self.assertTrue(named_intent.enqueue(self.work, self.key, self.gap, self.digest, {'premise': 'test a lemma'}))
        self.desk.advance()
        start = self.desk.now
        with patch.object(desk.upstream, 'available', return_value=False):
            self.desk.run_schedule(jumps=[start + 5], requests=[
                (start, 'next', {'handle': desk.HANDLE, 'gap': self.gap}, reply({'gap': None})),
                (start + 5, 'next', {'handle': desk.HANDLE}, reply({'gap': None}))])
        self.assertEqual((named_intent.project(self.work, self.key) or {}).get('state'), 'empty')
        self.assertTrue(named_intent.enqueue(self.work, self.key, self.gap, self.digest, {}))
        self.assertIsNone(self.desk.status()['intake_target'])

    def test_later_research_handoff_cannot_displace_the_ordinary_refill(self):
        self.desk.cmd('arm')
        self.assertTrue(named_intent.enqueue(self.work, self.key, self.gap, self.digest, {}))
        start = self.desk.now

        def second():
            return named_intent.enqueue(self.work, '8' * 64, 'L-meta-8', self.digest, {})

        def named_reply():
            self.assertFalse(second(), 'named request still in flight')
            return reply({'gap': None})

        def refill_at():
            self.assertFalse(second(), 'named empty must yield its ordinary refill')
            yield start + 5

        def refill_reply():
            self.assertTrue(second(), 'the scheduler has already sent the ordinary refill')
            return reply({'gap': None})

        with patch.object(desk.upstream, 'available', return_value=False):
            self.desk.run_schedule(jumps=refill_at(), requests=[
                (start, 'next', {'handle': desk.HANDLE, 'gap': self.gap}, named_reply),
                (start + 5, 'next', {'handle': desk.HANDLE}, refill_reply)])
        self.assertEqual(self.desk.status()['intake_target'], 'L-meta-8')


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

    def test_retained_provider_reset_is_visible_without_a_new_pr_observation(self):
        self.assertTrue(feed.sync(self.db, self.collection))
        with journal(self.collection, write=True) as db:
            put(db, 'advisory_source', {'retry_at': 1200})
        self.assertTrue(feed.sync(self.db, self.collection))
        self.assertEqual(controller.github_wait(self.db, 1199), 1200)
        self.assertIsNone(controller.github_wait(self.db, 1200))


class SlotDispatch(unittest.TestCase):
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
