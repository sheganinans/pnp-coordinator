"""Offline recovery against disposable native and completion receipts."""
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict
import unittest
from unittest.mock import patch
from uuid import UUID

import desk
import lead_tools
import lifecycle
import native_dispatch


NOW = 1_700_000_000
GAP = 'L-meta-42'
BASE = 'a' * 40
SESSION = 'OriginalMain'
SOURCE = b'theorem candidate : True := trivial\n'
DIGEST = sha256(SOURCE).hexdigest()


class _Checkpoint(TypedDict):
    phase: str
    revision: int


class _Disposition(TypedDict):
    reason: str
    evidence: str


WORKING: _Checkpoint = {'phase': 'working', 'revision': 0}
DISPOSITION: _Disposition = {'reason': 'missing_lemma', 'evidence': 'The fixed premise is still unresolved.'}


class LeadRecoveryTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.work = Path(fixture.name).resolve()
        self.authority = self.work / 'authority.json'
        self.auth = dict(handle=desk.HANDLE, not_before=0, retired=[], handoff='offline recovery fixture')
        self.authority.write_text(json.dumps(self.auth))
        self.authority.chmod(0o600)
        clock = patch.object(lifecycle.time, 'time', return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        stop = patch.object(desk, '_observed_stop', return_value=None)
        self.stop = stop.start()
        self.addCleanup(stop.stop)

    def issue(self, number=1, *, stage='dispatched'):
        lease = str(UUID(int=number))
        stem = GAP.replace('-', '_')
        receipt = {'gap': {'id': GAP, 'file': f'lean/PEqualNP/Outside/{stem}.lean',
                           'module': f'PEqualNP.Outside.{stem}', 'statement': 'True', 'imports': []},
                   'lease': {'id': lease, 'expires_at': datetime.fromtimestamp(NOW + 600, timezone.utc).isoformat()}}
        with desk.writer(self.work) as db, db:
            self.assertEqual(desk.apply_reply(db, {'action': 'next'}, desk.Reply(200, None, json.dumps(receipt).encode()),
                                              NOW, self.auth, NOW), ('grant ' + GAP, 0))
            db.execute('UPDATE intake SET armed=1')
        run = self.work / 'runs' / f'prepared-{number}'
        scratch = run / 'scratch'
        scratch.mkdir(parents=True)
        (scratch / 'proof.lean').write_bytes(SOURCE)
        token = lifecycle.issue(self.work, GAP, lease, run, BASE, now=NOW)
        job, agent = f'Job{number}', f'Agent{number}'
        with desk._local_writer(self.work) as db:
            reserved = native_dispatch._reserve(db, self.work, str(run), BASE, SESSION, NOW, None)
            claim = native_dispatch._claim(db, str(run), reserved['attempt'], SESSION)
            self.assertEqual(native_dispatch._begin(db, self.work, claim, NOW, None, None), {'state': 'invoking'})
            if stage != 'invoking':
                claim = native_dispatch._claim(db, str(run), reserved['attempt'], SESSION)
                self.assertEqual(native_dispatch._record(db, self.work, claim, job, agent, NOW,
                                                        BASE if stage == 'stale' else None)['state'], stage)
        return lead_tools.LeadRecovery(run=run, session=SESSION, job=job, agent=agent, work=self.work), lease, token

    def rows(self, sql):
        with lifecycle._reader(self.work) as db:
            assert db is not None
            return [tuple(row) for row in db.execute(sql)]

    def fence_state(self):
        return tuple(self.rows(f'SELECT * FROM {table}') for table in
                     ('native_dispatch', 'dispatched', 'intake', 'intake_drain', 'request', 'upstream_stop'))

    def test_only_original_receipt_and_private_binding(self):
        recovery, lease, token = self.issue()
        before = self.fence_state()
        for changes in ({'run': self.work / 'runs' / 'wrong'}, {'session': 'OtherMain'},
                        {'job': 'OtherJob'}, {'agent': 'DifferentOriginalLead'}):
            with self.subTest(changes=changes), patch.object(lifecycle, 'mount_token') as mount:
                with self.assertRaisesRegex(desk.DeskError, 'no matching original native dispatch receipt'):
                    replace(recovery, **changes).status()
                mount.assert_not_called()
        status = recovery.status()
        self.assertEqual((status['gap'], status['phase'], status['revision'], status['accepting']),
                         (GAP, 'working', 0, True))
        self.assertNotIn(token, repr((recovery, status)))
        self.assertNotIn(lease, repr((recovery, status)))
        self.assertEqual(self.fence_state(), before)

    def test_repeated_owner_submit_freezes_one_revision_during_drain(self):
        recovery, _, _ = self.issue()
        with desk._local_writer(self.work) as db:
            db.execute('UPDATE intake SET armed=0')
            db.execute('INSERT INTO intake_drain VALUES (1)')
        before = self.fence_state()
        with patch.object(lead_tools, 'tool', create=True, side_effect=AssertionError('unexpected registration')) as tool:
            with self.assertRaisesRegex(desk.DeskError, 'status changed'):
                recovery.submit(phase='repair', revision=0, filename='proof.lean', sha256=DIGEST)
            with self.assertRaisesRegex(desk.DeskError, 'status changed'):
                recovery.submit(phase='working', revision=1, filename='proof.lean', sha256=DIGEST)
            with self.assertRaisesRegex(desk.DeskError, 'candidate basename'):
                recovery.submit(**WORKING, filename='../proof.lean', sha256=DIGEST)
            with self.assertRaisesRegex(desk.DeskError, 'bytes do not match'):
                recovery.submit(**WORKING, filename='proof.lean', sha256='0' * 64)
            status = recovery.submit(**WORKING, filename='proof.lean', sha256=DIGEST)
            self.assertEqual((status['phase'], status['revision']), ('queued', 1))
            (Path(recovery.run) / 'scratch' / 'proof.lean').write_bytes(b'new scratch, not the frozen bytes')
            with self.assertRaisesRegex(desk.DeskError, 'not accepting'):
                recovery.submit(**WORKING, filename='proof.lean', sha256=DIGEST)
            with self.assertRaisesRegex(desk.DeskError, 'not accepting'):
                recovery.finish(**WORKING, **DISPOSITION)
            tool.assert_not_called()
        self.assertEqual(self.rows('SELECT revision,source,source_sha FROM lead_job'), [(1, SOURCE, DIGEST)])
        self.assertEqual(self.fence_state(), before)

    def test_original_repair_uses_current_revision_without_redispatch(self):
        recovery, _, _ = self.issue()
        before = self.fence_state()
        recovery.submit(**WORKING, filename='proof.lean', sha256=DIGEST)
        queued, = lifecycle.jobs(self.work, now=NOW)
        self.assertTrue(lifecycle.transition(self.work, queued, 'checking', now=NOW))
        checking, = lifecycle.jobs(self.work, now=NOW)
        self.assertTrue(lifecycle.transition(self.work, checking, 'repair', now=NOW, message='fixture rejection'))
        repaired = SOURCE + b'-- revised\n'
        (Path(recovery.run) / 'scratch' / 'proof.lean').write_bytes(repaired)
        digest = sha256(repaired).hexdigest()
        with self.assertRaisesRegex(desk.DeskError, 'status changed'):
            recovery.submit(phase='repair', revision=0, filename='proof.lean', sha256=digest)
        self.assertEqual(self.rows('SELECT revision,source FROM lead_job'), [(1, SOURCE)])
        status = recovery.submit(phase='repair', revision=1, filename='proof.lean', sha256=digest)
        self.assertEqual((status['phase'], status['revision']), ('queued', 2))
        self.assertEqual(self.rows('SELECT revision,source FROM lead_job'), [(2, repaired)])
        self.assertEqual(self.fence_state(), before)

    def test_finish_then_confirm_and_never_follow_reoffered_gap(self):
        recovery, lease, _ = self.issue()
        before = self.fence_state()
        with self.assertRaisesRegex(desk.DeskError, 'unresolved release reason'):
            recovery.finish(**WORKING, reason='submitted', evidence='No proof was submitted.')
        self.assertEqual(recovery.finish(**WORKING, **DISPOSITION)['release'], 'queued')
        with self.assertRaisesRegex(desk.DeskError, 'not accepting'):
            recovery.finish(**WORKING, **DISPOSITION)
        self.assertEqual(self.fence_state(), before)
        self.assertEqual(self.rows('SELECT lease,reason FROM release_queue'), [(lease, DISPOSITION['reason'])])
        with desk._local_writer(self.work) as db:
            desk.close_lease(db, dict(lease=lease, gap=GAP, action='release'), DISPOSITION['reason'])
        newer, _, _ = self.issue(2)
        self.assertEqual(recovery.status()['release'], 'confirmed')
        self.assertTrue(newer.status()['accepting'])
        with self.assertRaisesRegex(desk.DeskError, 'not accepting'):
            recovery.finish(**WORKING, **DISPOSITION)
        with self.assertRaisesRegex(desk.DeskError, 'no matching original native dispatch receipt'):
            replace(recovery, run=newer.run).status()
        self.assertEqual(newer.status()['revision'], 0)
        self.assertEqual(self.rows('SELECT * FROM release_queue'), [])

    def test_expiry_and_uncertain_release_do_not_accept_work(self):
        recovery, lease, _ = self.issue()
        self.clock.return_value = NOW + 600
        self.assertTrue(recovery.status()['stale'])
        with self.assertRaisesRegex(desk.DeskError, 'not accepting'):
            recovery.submit(**WORKING, filename='proof.lean', sha256=DIGEST)
        self.clock.return_value = NOW
        with desk._local_writer(self.work) as db:
            db.execute('INSERT INTO request(id,action,gap,lease,sent,floor) VALUES (?,?,?,?,?,?)',
                       ('uncertain', 'release', GAP, lease, NOW, NOW))
        before = self.fence_state()
        self.assertEqual(recovery.status()['release'], 'pending')
        with self.assertRaisesRegex(desk.DeskError, 'not accepting'):
            recovery.finish(**WORKING, **DISPOSITION)
        self.assertEqual(self.fence_state(), before)
        self.assertEqual(self.rows('SELECT * FROM release_queue'), [])

    def test_invoking_or_stale_receipts_cannot_be_adopted(self):
        original, lease, _ = self.issue(stage='invoking')
        with self.assertRaisesRegex(desk.DeskError, 'no matching original native dispatch receipt'):
            original.status()
        with desk._local_writer(self.work) as db:
            desk.close_lease(db, dict(lease=lease, gap=GAP, action='beat'), 'superseded')
        stale, _, _ = self.issue(2, stage='stale')
        before = self.fence_state()
        with self.assertRaisesRegex(desk.DeskError, 'no matching original native dispatch receipt'):
            stale.finish(**WORKING, **DISPOSITION)
        self.assertEqual(self.fence_state(), before)

    def test_observed_and_latched_stop_refuse_without_rearming_or_writing(self):
        recovery, _, _ = self.issue()
        self.stop.return_value = BASE
        before = self.fence_state()
        self.assertTrue(recovery.status()['stopped'])
        self.assertFalse(recovery.status()['accepting'])
        with self.assertRaisesRegex(desk.DeskError, 'upstream STOP'):
            recovery.submit(**WORKING, filename='proof.lean', sha256=DIGEST)
        self.assertEqual(self.fence_state(), before)
        with desk._local_writer(self.work) as db:
            desk._latch_stop(db, BASE)
        self.stop.return_value = None
        before = self.fence_state()
        self.assertTrue(recovery.status()['stopped'])
        with self.assertRaisesRegex(desk.DeskError, 'upstream STOP'):
            recovery.finish(**WORKING, **DISPOSITION)
        self.assertEqual(self.fence_state(), before)
        self.assertEqual(self.rows('SELECT revision FROM lead_job'), [(0,)])
        self.assertEqual(self.rows('SELECT * FROM release_queue'), [])
