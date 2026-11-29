"""Offline ledger fixtures for checked-only intake; no real desk transport."""
import argparse
from contextlib import contextmanager
import fcntl
from hashlib import sha1, sha256
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

import checked_pool as pool
import desk
import named_intent


@contextmanager
def producer_gate(work):
    directory = work / named_intent.STATE_DIRECTORY
    directory.mkdir(exist_ok=True)
    with (directory / pool.GATE_NAME).open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield stream


class CheckedPoolTests(unittest.TestCase):
    START = 1_700_000_000
    GAP = 'L-meta-29751'
    OTHER = 'L-meta-29752'
    ORIGIN = str(UUID(int=407))

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.gate = self.enterContext(producer_gate(self.work))
        self.private_json(self.work / 'authority.json', dict(handle=desk.HANDLE, not_before=0, retired=[],
                          handoff='offline fixture'))
        repo = self.work / 'proofs'
        repo.mkdir()
        self.git('init', '-q')
        self.git('commit', '--allow-empty', '-qm', 'accepted fixture')
        self.pin = self.git('rev-parse', 'HEAD')
        self.git('update-ref', desk.upstream.UPSTREAM_REF, self.pin)
        self.proof_path = desk._proof_path(self.GAP)
        statement = 'True'
        self.posted = dict(id=self.GAP, file=self.proof_path, module='PEqualNP.Outside.L_meta_29751',
                           statement=statement, imports=['Mathlib'], kind='check')
        self.statement = sha256(statement.encode()).hexdigest()
        self.data = b'theorem PEqualNP.Outside.L_meta_29751 : True := by trivial\n'
        self.digest = sha256(self.data).hexdigest()
        self.key = sha256(json.dumps([self.GAP, self.statement, {'kind': 'checked', 'source_sha256': self.digest}],
                                    sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        self.stage = self.work / 'verify' / 'retained'
        attempt = self.stage / 'attempt.fixture'
        self.source = attempt / 'tree' / self.proof_path
        self.source.parent.mkdir(parents=True)
        self.stage.chmod(0o700)
        self.source.write_bytes(self.data)
        self.source.chmod(0o600)
        self.ready_path = self.stage / 'publisher-ready.json'
        self.ready = dict(ready_at='2023-11-14T22:13:20+00:00', base=self.pin, gap=self.GAP, mode='check',
                          verifier=self.pin, path=self.proof_path,
                          git_blob=sha1(b'blob %d\0' % len(self.data) + self.data).hexdigest(),
                          statement_sha256=self.statement, validation='pinned-build')
        self.private_json(self.ready_path, dict(attempt=attempt.name, ready=self.ready))
        self.private_json(attempt / 'checker-receipt.json', {'gap': self.posted})
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE intake SET armed=1')
            db.execute('INSERT INTO lease(id,gap,receipt,expiry,closed) VALUES(?,?,?,?,?)',
                       (self.ORIGIN, self.GAP, json.dumps({'gap': self.posted, 'lease': {'id': self.ORIGIN}}),
                        self.START - 10, 'out_of_time'))

    def private_json(self, path, body):
        path.write_text(json.dumps(body))
        path.chmod(0o600)
        return path

    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.work / 'proofs', '-c', 'user.name=Fixture',
                                        '-c', 'user.email=fixture@example.invalid', *args]).decode().strip()

    def offer(self, **changes):
        pool.offer(self.work, **(dict(key=self.key, gap=self.GAP, statement=self.statement, stage=self.stage,
                                     digest=self.digest, now=self.START) | changes))

    def board(self, at, values):
        pool.observe(self.work, values, self.START + at)

    def select(self, at):
        # Each turn opens a new connection, just as after a scheduler restart.
        with desk.writer(self.work) as db:
            return pool.select(self.work, db, self.START + at)

    def dispatch(self, at, body, *, gap=None, hard=False):
        now = self.START + at
        args = argparse.Namespace(command='next', hard=hard, unit=gap, proof_of=gap is not None)

        def transport(action, params):
            self.assertEqual(action, 'next')
            expected = {'handle': desk.HANDLE}
            if gap:
                expected |= {'gap': gap, 'have': 'proof'}
            if hard:
                expected['hard'] = '1'
            self.assertEqual(params, expected)
            if isinstance(body, Exception):
                raise body
            return desk.Reply(200, None, json.dumps(body).encode())

        with desk.writer(self.work) as db:
            return desk.dispatch(db, args, desk.authority(self.work), lambda: now, transport, schedule_work=self.work)

    def begin_attempt(self):
        self.offer()
        self.board(10, {self.GAP: True})
        self.dispatch(10, {'gap': None})
        self.assertTrue(self.select(30))

    def artifact(self):
        [artifact] = pool.status(self.work)['artifacts']
        return artifact

    def test_wait_uses_original_empty_observation_and_keeps_prior_attempt(self):
        self.begin_attempt()
        self.dispatch(30, {'gap': None, 'retry_after_s': 90}, gap=self.GAP)
        self.dispatch(60, {'gap': None})
        self.assertFalse(self.select(119))
        [prior] = self.artifact()['attempts']
        self.assertEqual((prior['state'], prior['observed_at'], prior['retry_at']),
                         ('wait', self.START + 30, self.START + 120))
        self.assertTrue(self.select(120))
        first, second = self.artifact()['attempts']
        self.assertEqual(first, prior)
        self.assertEqual((first['ordinal'], second['ordinal']), (1, 2))
        self.assertNotEqual(first['key'], second['key'])
        with named_intent.reader(self.work) as db:
            attempts = {row['id']: row for row in db.execute('SELECT * FROM opportunity_intent')}
            self.assertIsNotNone(attempts[first['key']]['request'])
            self.assertIsNone(attempts[second['key']]['request'])
            self.assertEqual(json.loads(attempts[second['key']]['hint']), {'source_sha256': self.digest})

    def test_recovered_explicit_wait_uses_evidence_observation_not_recovery_time(self):
        self.begin_attempt()
        with self.assertRaises(desk._UncertainRequest):
            self.dispatch(30, OSError('offline timeout'), gap=self.GAP)
        with desk.writer(self.work) as db:
            request = db.execute('SELECT id FROM request WHERE outcome IS NULL').fetchone()[0]
            evidence = self.private_json(self.work / 'evidence.json', dict(
                request=request, outcome='reply', action='next', gap=self.GAP, lease=None, handle=desk.HANDLE,
                source='offline exact receipt fixture', status=200, observed_at=self.START + 33,
                body={'gap': None, 'retry_after_s': 60}))
            desk.recover(db, argparse.Namespace(request=request, evidence=evidence, board=None),
                         desk.authority(self.work), self.START + 55)
        self.dispatch(60, {'gap': None})
        self.assertFalse(self.select(92))
        self.assertTrue(self.select(93))
        [prior, _] = self.artifact()['attempts']
        self.assertEqual(prior['observed_at'], self.START + 33)

    def test_timed_bare_empty_still_needs_board_entry_and_uses_a_distinct_request(self):
        self.begin_attempt()
        self.dispatch(30, {'gap': None}, gap=self.GAP)
        self.dispatch(60, {'gap': None})
        self.assertFalse(self.select(1829))
        with named_intent.reader(self.work) as db:
            prior = db.execute('SELECT state,observed_at,retry_at FROM checked_pool_attempt').fetchone()
            self.assertEqual(tuple(prior), ('parked', self.START + 30, self.START + 1830))
        self.board(1830, {})
        self.assertFalse(self.select(1830))  # Still needs an exact offerable board entry.
        self.board(1831, {self.GAP: True})  # Missing to true is not a positive transition.
        self.assertTrue(self.select(1831))
        first, second = self.artifact()['attempts']
        self.assertEqual((first['state'], first['retry_at'], second['state']),
                         ('parked', self.START + 1830, 'queued'))
        self.assertEqual((first['ordinal'], second['ordinal']), (1, 2))
        self.assertNotEqual(first['key'], second['key'])
        self.dispatch(1831, {'gap': None}, gap=self.GAP)
        with named_intent.reader(self.work) as db:
            attempts = db.execute('''SELECT i.request,r.gap,r.outcome,m.mode,p.stage
                FROM checked_pool_attempt t JOIN opportunity_intent i ON i.id=t.intent
                JOIN request r ON r.id=i.request JOIN request_intake m ON m.request=r.id
                JOIN intake_proof_request p ON p.request=r.id ORDER BY t.ordinal''').fetchall()
        self.assertEqual(len(attempts), 2)
        self.assertNotEqual(attempts[0]['request'], attempts[1]['request'])
        for attempt in attempts:
            self.assertEqual(tuple(attempt)[1:], (self.GAP, 'empty', 'named', str(self.stage)))

    def test_bare_empty_is_eligible_at_exact_retry_boundary(self):
        self.begin_attempt()
        self.dispatch(30, {'gap': None}, gap=self.GAP)
        self.assertFalse(self.select(1830))  # Latest next was named, not ordinary.
        self.dispatch(1830, {'gap': None})
        self.assertTrue(self.select(1830))

    def test_bare_empty_can_retry_early_only_on_positive_exact_board_transition(self):
        self.begin_attempt()
        self.dispatch(30, {'gap': None}, gap=self.GAP)
        self.dispatch(60, {'gap': None})
        self.assertFalse(self.select(90))
        self.board(31, {self.GAP: True, self.OTHER: False})
        self.board(32, {self.GAP: True, self.OTHER: True})
        self.assertFalse(self.select(1000))
        self.board(33, {})
        self.assertIsNone(self.artifact()['offerable'])
        self.board(34, {self.GAP: True})
        self.assertFalse(self.select(1000))
        self.board(29, {self.GAP: False})  # stale and out of order
        self.board(35, {self.GAP: True})
        self.assertFalse(self.select(1000))
        self.board(36, {self.GAP: False})
        self.assertFalse(self.select(1000))
        self.board(37, {self.GAP: True})
        self.assertTrue(self.select(1000))
        self.assertEqual([t['state'] for t in self.artifact()['attempts']], ['parked', 'queued'])

    def test_malformed_wait_is_transition_only(self):
        self.begin_attempt()
        at = 30
        for ordinal, wait in enumerate((True, None, '60', 60.0, 0, 3601), 1):
            with self.subTest(wait=wait):
                self.dispatch(at, {'gap': None, 'retry_after_s': wait}, gap=self.GAP)
                self.dispatch(at + 30, {'gap': None})
                self.assertFalse(self.select(at + 4000))
                prior = self.artifact()['attempts'][-1]
                self.assertEqual((prior['ordinal'], prior['state'], prior['retry_at']), (ordinal, 'parked', None))
                self.board(at + 4001, {self.GAP: False})
                self.board(at + 4002, {self.GAP: True})
                at += 4002
                self.assertTrue(self.select(at))

    def test_pending_and_uncorroborated_captured_reply_remain_fenced(self):
        self.begin_attempt()
        with self.assertRaises(desk._UncertainRequest):
            self.dispatch(30, OSError('offline timeout'), gap=self.GAP)
        self.board(40, {self.GAP: False})
        self.board(50, {self.GAP: True})
        self.assertFalse(self.select(4000))
        [prior] = self.artifact()['attempts']
        self.assertEqual(prior['state'], 'pending')
        with desk.writer(self.work) as db, db:
            request = db.execute('SELECT id FROM request WHERE outcome IS NULL').fetchone()[0]
            # An outcome label without the original 2xx, timestamp and valid empty body is not a receipt.
            db.execute("UPDATE request SET outcome='empty',body=? WHERE id=?", (b'{"retry_after_s":1}', request))
        self.assertEqual(self.artifact()['attempts'][0]['state'], 'ambiguous')
        # Record a subsequent ordinary empty as an independent durable fixture; the old malformed row
        # deliberately cannot be sent through the normal scheduler's poll accounting.
        with desk.writer(self.work) as db, db:
            now = self.START + 80
            db.execute("INSERT INTO request(id,action,sent,floor,received,status,body,outcome) "
                       "VALUES ('ordinary','next',?,?,?,?,?,'empty')", (now, now + 15, now, 200, b'{"gap":null}'))
            db.execute("INSERT INTO request_intake VALUES ('ordinary','ordinary')")
        self.assertFalse(self.select(4000))
        self.assertEqual(len(self.artifact()['attempts']), 1)
        redacted = json.dumps(pool.status(self.work))
        self.assertNotIn(request, redacted)
        self.assertNotIn(self.ORIGIN, redacted)

    def test_stage_and_original_assignment_are_admission_gates(self):
        with self.assertRaises(named_intent.NotAdmissible):
            self.offer(digest='0' * 64)
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE lease SET receipt=? WHERE id=?',
                       (json.dumps({'gap': self.posted | {'imports': ['Different']}}), self.ORIGIN))
        with self.assertRaisesRegex(named_intent.NotAdmissible, 'original-assignment-mismatch'):
            self.offer()
        self.assertEqual(pool.status(self.work)['artifacts'], [])
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE lease SET receipt=? WHERE id=?', (json.dumps({'gap': self.posted}), self.ORIGIN))
        self.private_json(self.ready_path, dict(attempt='attempt.fixture', ready=self.ready | {'verifier': '1' * 40}))
        with self.assertRaises(named_intent.NotAdmissible):
            self.offer()
        self.private_json(self.ready_path, dict(attempt='attempt.fixture', ready=self.ready))
        self.offer()
        self.offer()
        with self.assertRaisesRegex(named_intent.NotAdmissible, 'immutable'):
            self.offer(stage=self.stage.parent / 'different')
        artifact = self.artifact()
        self.assertEqual((artifact['base'], artifact['verifier'], artifact['stage']),
                         (self.pin, self.pin, 'verify/retained'))

    def test_resumed_pool_target_rechecks_digest_and_leaves_manual_target_alone(self):
        self.begin_attempt()
        with desk.writer(self.work) as db:
            self.assertTrue(pool.validate_queued(self.work, db, self.START + 30, self.GAP))
        self.source.write_bytes(self.data + b'-- changed\n')
        with desk.writer(self.work) as db:
            self.assertFalse(pool.validate_queued(self.work, db, self.START + 31, self.GAP))
            self.assertIsNone(db.execute('SELECT gap FROM intake_proof_target').fetchone())
            self.assertEqual(db.execute('SELECT request,state FROM opportunity_intent').fetchone()[:], (None, 'cancelled'))
            with db:
                db.execute('INSERT INTO intake_proof_target VALUES(1,?,?)', (self.GAP, str(self.stage)))
            self.assertTrue(pool.validate_queued(self.work, db, self.START + 32, self.GAP))
            self.assertIsNotNone(db.execute('SELECT gap FROM intake_proof_target').fetchone())
        self.assertEqual(self.artifact()['retired'], 'stage-changed')

    def test_resumed_target_with_changed_correlation_stays_fenced(self):
        self.begin_attempt()
        with desk.writer(self.work) as db:
            with db:
                db.execute('UPDATE intake_proof_target SET stage=?', (str(self.stage / 'other'),))
            with self.assertRaises(desk._ScheduleChanged):
                pool.validate_queued(self.work, db, self.START + 31, self.GAP)
            self.assertEqual(db.execute('SELECT stage FROM intake_proof_target').fetchone()[0],
                             str(self.stage / 'other'))
            self.assertEqual(db.execute('SELECT state FROM opportunity_intent').fetchone()[0], 'queued')

    def test_legacy_exact_attempt_is_imported_but_never_replayed(self):
        with desk.writer(self.work) as db, db:
            db.execute(named_intent.SCHEMA)
            db.execute("INSERT INTO opportunity_intent VALUES(?,?,?,?,?,'cancelled',NULL,NULL)",
                       (self.key, self.GAP, str(self.stage), self.statement, '{}'))
        self.offer()
        self.board(10, {self.GAP: True})
        self.dispatch(10, {'gap': None})
        self.assertFalse(self.select(30))
        artifact = self.artifact()
        self.assertEqual(artifact['retired'], 'legacy-attempt')
        [original] = artifact['attempts']
        self.assertEqual((original['key'], original['ordinal'], original['state']), (self.key, 0, 'legacy'))

    def test_accepted_path_retires_candidate_without_installing_intent(self):
        self.offer()
        self.board(10, {self.GAP: True})
        self.dispatch(10, {'gap': None})
        self.board(15, {})
        repo = self.work / 'proofs'
        accepted = repo / self.proof_path
        accepted.parent.mkdir(parents=True)
        accepted.write_bytes(self.data)
        self.git('add', self.proof_path)
        self.git('commit', '-qm', 'exact accepted path')
        self.git('update-ref', desk.upstream.UPSTREAM_REF, 'HEAD')
        self.assertTrue(pool.retire_accepted(self.work))
        self.assertFalse(self.select(30))
        artifact = self.artifact()
        self.assertEqual((artifact['retired'], artifact['attempts']), ('accepted', []))

    def test_initial_selection_requires_confirmed_ordinary_empty(self):
        self.offer()
        self.board(10, {self.GAP: True})
        self.assertFalse(self.select(10))
        self.dispatch(10, {'gap': None}, hard=True)
        self.assertFalse(self.select(30))
        self.dispatch(30, {'gap': None})
        self.assertTrue(self.select(60))

    def test_stopping_producer_prevents_the_unsent_exact_attempt(self):
        self.offer()
        self.board(10, {self.GAP: True})
        self.dispatch(10, {'gap': None})
        self.assertTrue(self.select(30))
        fcntl.flock(self.gate, fcntl.LOCK_UN)
        with desk.writer(self.work) as db:
            self.assertFalse(pool.validate_queued(self.work, db, self.START + 30, self.GAP))
            self.assertFalse(db.execute('SELECT 1 FROM intake_proof_target').fetchone())
        artifact = self.artifact()
        self.assertEqual(artifact['retired'], 'producer-inactive')
        self.assertEqual([attempt['state'] for attempt in artifact['attempts']], ['cancelled'])

    def test_eligible_turn_rechecks_once_without_sqlite_write_lock(self):
        self.offer()
        self.board(10, {self.GAP: True})
        self.dispatch(10, {'gap': None})
        verify = desk._checked_intake_stage

        def check(*args, **kwargs):
            with desk._local_writer(self.work) as db:
                self.assertTrue(pool.contains_open(db, self.GAP))
            return verify(*args, **kwargs)

        with patch.object(desk, '_checked_intake_stage', side_effect=check) as checked:
            self.assertTrue(self.select(30))
            checked.assert_called_once()


if __name__ == '__main__':
    unittest.main()
