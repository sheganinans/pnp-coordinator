"""Offline dispatch reconciliation against real lease and lifecycle journals."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stdout
from datetime import datetime, timezone
import fcntl
import io
import json
from hashlib import sha256
import os
from pathlib import Path
import select
import signal
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from uuid import UUID

import brief
import desk
import dispatch_sweep
import lead_tools
import lifecycle
import lifecycle_runner
import native_dispatch
import prepare_grant
import research_signal


NOW = 1_700_000_000
BASE = 'a' * 40
GAP = 'L-meta-42'


class DispatchSweep(unittest.TestCase):
    def setUp(self):
        scratch = desk.WORK / 'verify' / 'dispatch-sweep'
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        fixture = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(fixture.cleanup)
        self.work = Path(fixture.name)
        self.authority = self.work / 'authority.json'
        self.auth = dict(handle=desk.HANDLE, retired=[], handoff='offline fixture', not_before=0)
        self.authority.write_text(json.dumps(self.auth))
        self.authority.chmod(0o600)
        self.messages = []
        self.calls = []
        self.expected_notes = ()
        self.do_prepare = self.ready_files
        self.prepare_files = prepare_grant._prepare_files
        patcher = patch.object(prepare_grant, '_prepare_files', side_effect=self.external_files)
        patcher.start()
        self.addCleanup(patcher.stop)

    def grant(self, generation, gap=GAP, *, expiry=NOW + 300, kind=None, imports=()):
        token = str(UUID(int=generation))
        stem = gap.replace('-', '_')
        receipt = {'gap': {'id': gap, 'module': f'PEqualNP.Outside.{stem}',
                           'file': f'lean/PEqualNP/Outside/{stem}.lean', 'statement': 'True', 'imports': list(imports)},
                   'lease': {'id': token, 'expires_at': datetime.fromtimestamp(expiry, timezone.utc).isoformat()}}
        if kind is not None:
            receipt['gap']['kind'] = kind
            receipt['lease']['terms'] = {'kind': kind, 'level': 'solid'}
        with desk.writer(self.work) as db, db:
            self.assertEqual(desk.apply_reply(db, {'action': 'next'}, desk.Reply(200, None, json.dumps(receipt).encode()),
                                              NOW, self.auth, NOW), ('grant ' + gap, int(expiry <= NOW)))
        return token

    def arm(self):
        with desk._local_writer(self.work) as db:
            db.execute('UPDATE intake SET armed=1')

    def pending(self, db, gap, lease, action='beat'):
        db.execute('INSERT INTO request(id,action,gap,lease,sent,floor) VALUES (?,?,?,?,?,?)',
                   ('request-' + lease, action, gap, lease, NOW, NOW))

    def external_files(self, work, run, ref, receipt, evidence, notes, *, batch_pin=None):
        self.assertEqual(work, self.work)
        self.assertEqual((ref, evidence, notes), (None, None, self.expected_notes))
        receipt.seek(0)
        data = json.loads(receipt.read())
        gap, lease = data['gap']['id'], data['lease']['id']
        self.calls.append((gap, lease))
        ref, present = self.do_prepare(gap, run)
        return ref, {'present': present}

    @staticmethod
    def ready_files(gap, run):
        (run / 'scratch').mkdir()
        return BASE, False

    @contextmanager
    def sweep(self, workers=dispatch_sweep.PREPARE_WORKERS):
        with prepare_grant.ownership(self.work), ThreadPoolExecutor(max_workers=workers) as executor:
            yield dispatch_sweep.Sweep(self.work, executor, clock=lambda: NOW, emit=self.messages.append)

    @staticmethod
    def drain(sweep):
        for future in tuple(sweep.in_flight.values()):
            future.exception(timeout=5)
        sweep.step()

    def status(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(dispatch_sweep.main(['status'], work=self.work, clock=lambda: NOW), 0)
        return json.loads(output.getvalue())

    def native(self, *args, now=NOW):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(native_dispatch.main(list(map(str, args)), work=self.work, clock=lambda: now), 0)
        return json.loads(output.getvalue())

    def test_manual_preparation_preserves_selected_frontier_notes(self):
        lease = self.grant(1)
        self.expected_notes = (23, 17)
        with prepare_grant.ownership(self.work):
            result = prepare_grant.prepare(GAP, None, None, self.expected_notes, work=self.work, clock=lambda: NOW)
        self.assertEqual(result['state'], 'ready')
        self.assertEqual(self.calls, [(GAP, lease)])
        self.assertEqual(self.status()['held'][0]['state'], 'ready')

    def test_native_claim_fences_manual_ack_and_ready_until_cancel(self):
        lease = self.grant(1)
        self.arm()
        run = self.work / 'runs' / 'prepared'
        (run / 'scratch').mkdir(parents=True)
        lifecycle.issue(self.work, GAP, lease, run, BASE, now=NOW)
        claim = self.native('reserve', run, BASE, 'MainSession')
        self.assertEqual(self.status()['held'][0]['state'], 'dispatch-reserved')
        self.assertEqual(self.native('reserve', run, BASE, 'OtherSession')['state'], 'ineligible')
        replacement = self.work / 'runs' / 'replacement'
        (replacement / 'scratch').mkdir(parents=True)
        with self.assertRaisesRegex(desk.DeskError, 'native dispatch claim'):
            lifecycle.issue(self.work, GAP, lease, replacement, BASE, now=NOW)
        with desk._local_writer(self.work) as db, self.assertRaisesRegex(desk.DeskError, 'native dispatch claim'):
            desk._ack_dispatch(db, GAP, NOW, run=str(run))
        self.assertEqual(self.native('cancel', run, claim['attempt'], 'MainSession')['state'], 'cancelled')
        self.assertEqual(self.status()['held'][0]['state'], 'ready')

    def test_native_registration_is_exact_and_idempotent_during_a_beat(self):
        lease = self.grant(1)
        self.arm()
        run = self.work / 'runs' / 'prepared'
        (run / 'scratch').mkdir(parents=True)
        lifecycle.issue(self.work, GAP, lease, run, BASE, now=NOW)
        claim = self.native('reserve', run, BASE, 'MainSession')
        key = (run, claim['attempt'], 'MainSession')
        self.assertEqual(self.native('begin', *key)['state'], 'invoking')
        self.assertEqual(self.native('reserve', run, BASE, 'MainSession')['state'], 'ineligible')
        self.assertEqual(self.status()['held'][0]['state'], 'dispatch-invoking')
        with desk._local_writer(self.work) as db:
            self.pending(db, GAP, lease)
        receipt = self.native('record', *key, 'NativeJob', 'NativeAgent')
        self.assertEqual(receipt, {'state': 'dispatched', 'job': 'NativeJob', 'agent': 'NativeAgent'})
        self.assertEqual(self.native('record', *key, 'NativeJob', 'NativeAgent'), receipt)
        self.assertTrue(self.status()['held'][0]['dispatched'])

    def scoped_completion(self):
        lease = self.grant(1)
        self.arm()
        run = self.work / 'runs' / 'scoped-completion'
        (run / 'scratch').mkdir(parents=True)
        lifecycle.issue(self.work, GAP, lease, run, BASE, now=NOW)
        attempt = self.native('reserve', run, BASE, 'MainSession')['attempt']
        self.native('begin', run, attempt, 'MainSession')
        self.native('record', run, attempt, 'MainSession', 'ExactJob', 'ExactLead')
        mounted = {}
        with patch.object(lead_tools, 'tool', side_effect=lambda fn, **info: mounted.update(call=fn, **info),
                          create=True):
            lead_tools.mount_lead(run, work=self.work)
        return run, mounted['call']

    @contextmanager
    def hold_completion_writer(self):
        acquiring = Event()
        journal = desk._journal

        @contextmanager
        def trace_writer(directory, **options):
            with journal(directory, **options) as db:
                db.set_trace_callback(lambda sql: acquiring.set() if sql == 'BEGIN IMMEDIATE' else None)
                yield db

        with desk._local_writer(self.work), patch.object(desk, '_journal', new=trace_writer):
            yield acquiring

    def test_scoped_completion_reports_status_and_queues_submission(self):
        run, tool = self.scoped_completion()
        with patch.object(lifecycle.time, 'time', return_value=NOW):
            status = tool('status')
            self.assertEqual((status['gap'], status['phase'], status['revision'], status['stale']),
                             (GAP, 'working', 0, False))
            self.assertIn('error', tool('assist', evidence='Standalone premise.'))
            self.assertIn('error', tool('assist_status'))
            source = b'theorem candidate : True := trivial\n'
            (run / 'scratch' / 'proof.lean').write_bytes(source)
            digest = sha256(source).hexdigest()

            with ThreadPoolExecutor(max_workers=1) as executor:
                with self.hold_completion_writer() as acquiring:
                    result = executor.submit(tool, 'submit', filename='proof.lean', sha256=digest)
                    self.assertTrue(acquiring.wait(5), 'candidate did not reach the journal writer')
                    # Keep the real writer busy beyond SQLite's five-second default.
                    with self.assertRaises(TimeoutError):
                        result.result(timeout=6)
                status = result.result(timeout=10)
            self.assertEqual((status.get('phase'), status.get('revision')), ('queued', 1), status)
            self.assertEqual(tool('status')['revision'], 1)

    def test_scoped_finish_rechecks_expiry_after_writer_wait(self):
        _, tool = self.scoped_completion()
        with patch.object(lifecycle.time, 'time', return_value=NOW) as clock:
            with ThreadPoolExecutor(max_workers=1) as executor:
                with self.hold_completion_writer() as acquiring:
                    result = executor.submit(tool, 'finish', reason='missing_lemma', evidence='Unproved premise.')
                    self.assertTrue(acquiring.wait(5), 'finish did not reach the journal writer')
                    clock.return_value = NOW + 300
                self.assertEqual(result.result(timeout=10), {'error': 'completion lease is not live and dispatched'})
            status = tool('status')
        self.assertEqual((status['phase'], status['revision'], status['stale']), ('working', 0, True))
        with desk._journal(self.work / 'desk') as db:
            self.assertIsNone(db.execute('SELECT 1 FROM release_queue').fetchone())

    def test_native_begin_does_not_cross_disarm_or_an_outstanding_release(self):
        lease = self.grant(1)
        self.arm()
        run = self.work / 'runs' / 'prepared'
        (run / 'scratch').mkdir(parents=True)
        lifecycle.issue(self.work, GAP, lease, run, BASE, now=NOW)
        claim = self.native('reserve', run, BASE, 'MainSession')
        key = (run, claim['attempt'], 'MainSession')
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE intake SET armed=0")
        self.assertEqual(self.native('begin', *key)['state'], 'ineligible')
        self.arm()
        with desk._local_writer(self.work) as db:
            self.pending(db, GAP, lease, 'release')
        self.assertEqual(self.native('begin', *key)['state'], 'ineligible')
        self.assertEqual(self.native('cancel', *key)['state'], 'cancelled')

    def test_late_native_and_manual_ack_cannot_ack_a_same_gap_reoffer(self):
        lease = self.grant(1)
        self.arm()
        old = self.work / 'runs' / 'old'
        (old / 'scratch').mkdir(parents=True)
        lifecycle.issue(self.work, GAP, lease, old, BASE, now=NOW)
        claim = self.native('reserve', old, BASE, 'MainSession')
        key = (old, claim['attempt'], 'MainSession')
        self.native('begin', *key)
        with desk._local_writer(self.work) as db:
            db.execute("UPDATE lease SET closed='gone' WHERE id=?", (lease,))
        reoffered = self.grant(2)
        new = self.work / 'runs' / 'new'
        (new / 'scratch').mkdir(parents=True)
        lifecycle.issue(self.work, GAP, reoffered, new, BASE, now=NOW)
        receipt = self.native('record', *key, 'OldJob', 'OldAgent')
        self.assertEqual(receipt, {'state': 'stale', 'job': 'OldJob', 'agent': 'OldAgent'})
        self.assertEqual(self.native('record', *key, 'OldJob', 'OldAgent'), receipt)
        with desk._local_writer(self.work) as db, self.assertRaisesRegex(desk.DeskError, 'exact prepared run'):
            desk._ack_dispatch(db, GAP, NOW, run=str(old))
        row, = self.status()['held']
        self.assertEqual((row['run'], row['state']), (str(new), 'ready'))

    def test_explicit_prove_receipt_is_prepared_without_rewriting_journal(self):
        lease = self.grant(1, kind='prove')
        with desk.writer(self.work) as db:
            before = db.execute('SELECT receipt FROM lease WHERE id=?', (lease,)).fetchone()[0]
        self.arm()
        with self.sweep() as sweep:
            sweep.step()
            self.drain(sweep)
        self.assertEqual(self.calls, [(GAP, lease)])
        row, = self.status()['held']
        self.assertEqual((row['state'], row['dispatched']), ('ready', False))
        with desk.writer(self.work) as db:
            self.assertEqual(db.execute('SELECT receipt FROM lease WHERE id=?', (lease,)).fetchone()[0], before)

    def research_grant(self, *, stale=False):
        pin = self.import_repo()
        gap = 'L-fixture-research-42'
        lease = str(UUID(int=42))
        path, module = research_signal.target_names(gap)
        posted_at = '2023-11-14T00:00:00+00:00'
        imports = ['Mathlib', 'PEqualNP.Defs']
        source = f'import Mathlib\nimport PEqualNP.Defs\n\ntheorem {module} : True := by trivial\n'.encode()
        if stale:
            target = self.base / path
            target.parent.mkdir()
            target.write_bytes(source)
            pin = self.import_commit()
        row = dict(schema=research_signal.SCHEMA, unit=gap, generation='000001', source_pin=pin,
                   proof_pin=pin, kind='prove', path=path, module=module, posted_at=posted_at, imports=imports,
                   statement_sha256=sha256(b'True').hexdigest(), source_sha256=sha256(source).hexdigest(),
                   verdict=f'ACCEPTED (check): {module}; axioms []', bytes=len(source))
        row['id'] = research_signal.signal_id(row)
        header = research_signal.canonical(row)
        (self.work / 'research-receipts').mkdir(mode=0o700)
        research_signal.receive(self.work / 'research-receipts', 1024 * 1024, io.BytesIO(header + b'\n' + source))
        receipt = {
            'gap': dict(id=gap, file=path, module=module, statement='True', imports=imports,
                        posted_at=posted_at, kind='prove'),
            'lease': dict(id=lease, owner=desk.HANDLE, terms=dict(kind='prove', level='solid'),
                          expires_at=datetime.fromtimestamp(NOW + 300, timezone.utc).isoformat()),
        }
        raw = research_signal.canonical(receipt)
        request = 'offline-research-request'
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE intake SET armed=1')
            db.execute("""INSERT INTO request(id,action,gap,sent,floor,received,status,body)
                          VALUES (?,'next',?,?,?,?,200,?)""", (request, gap, NOW, NOW, NOW, raw))
            db.execute("INSERT INTO request_intake VALUES (?,'named')", (request,))
            db.execute('INSERT INTO request_proof_default VALUES (?)', (request,))
            db.execute('INSERT INTO research_intake(signal,request,header) VALUES (?,?,?)',
                       (row['id'], request, header))
            req = db.execute('SELECT * FROM request WHERE id=?', (request,)).fetchone()
            self.assertEqual(desk.finish(db, req, desk.Reply(200, None, raw), NOW, self.auth, NOW, work=self.work),
                             (0, 'grant ' + gap))
        return row, lease, raw, source

    def test_research_sweep_queues_one_frozen_revision_for_the_trusted_checker(self):
        signal, lease, receipt, source = self.research_grant()
        popen = subprocess.Popen

        def git_only(args, *extra, **kwargs):
            self.assertEqual(Path(args[0]).name, 'git', 'prequeue must not invoke Lean or a checker')
            return popen(args, *extra, **kwargs)

        with (patch.object(lifecycle_runner.publisher, 'verify') as verify,
              patch.object(lifecycle_runner.upstream, 'terminal_step', return_value=False),
              patch.object(prepare_grant.own_publication, 'find_open', return_value=None),
              patch.object(subprocess, 'Popen', side_effect=git_only)):
            for _ in range(2):
                with self.sweep() as sweep:
                    sweep.step()
                    self.drain(sweep)
            self.assertEqual(self.calls, [])
            verify.assert_not_called()
            held, = self.status()['held']
            job, = lifecycle.jobs(self.work, now=NOW)
            self.assertEqual((held['state'], held['dispatched'], held['run']),
                             ('research-queued', False, job['run']))
            self.assertEqual(list((self.work / 'runs').iterdir()), [Path(job['run'])])
            self.assertEqual((job['provenance'], job['lease'], job['receipt'], job['base'],
                              job['phase'], job['revision'], job['source'], job['source_sha']),
                             ('research', lease, receipt, signal['proof_pin'], 'queued', 1, source,
                              signal['source_sha256']))
            self.assertFalse((self.work / 'desk' / 'completions').exists())
            with desk.writer(self.work) as db:
                self.assertFalse(native_dispatch._has_table(db))
                self.assertIsNone(db.execute('SELECT 1 FROM dispatched').fetchone())
            with desk._local_writer(self.work) as db, self.assertRaisesRegex(desk.DeskError, 'not a dispatch'):
                desk._ack_dispatch(db, job['gap'], NOW, run=job['run'])
            with self.assertRaisesRegex(desk.DeskError, 'no operator completion binding'):
                lifecycle.mount_token(self.work, job['run'])
            verify.return_value = {'inert_contract_only': True}
            runner = lifecycle_runner.Runner(self.work, clock=lambda: NOW)
            runner.verify(job)
            checking = dict(job, phase='checking')
            verify.assert_called_once_with(self.work, checking, runner.stage(checking), None)
            ready, = lifecycle.jobs(self.work, now=NOW)
            self.assertEqual((ready['phase'], ready['revision'], ready['source']), ('ready', 1, source))
            with desk._local_writer(self.work) as db:
                desk._queue_release(db, ready['gap'], 'other', None, NOW)
            self.assertEqual(lifecycle.jobs(self.work, now=NOW), [])
            self.assertFalse(lifecycle.transition(self.work, ready, 'push_pending', now=NOW, commit_sha=BASE))

    def test_research_metadata_checks_do_not_hold_the_desk_writer(self):
        signal, lease, _, _ = self.research_grant()
        other = self.grant(43)
        artifact = research_signal.artifact
        git = research_signal._local_git
        loading, loaded, checking, checked = (Event() for _ in range(4))

        def load(work, identity):
            loading.set()
            self.assertTrue(loaded.wait(5))
            return artifact(work, identity)

        def local_git(*args, **kwargs):
            checking.set()
            self.assertTrue(checked.wait(5))
            return git(*args, **kwargs)

        def touch_other():
            with desk._local_writer(self.work) as db:
                db.execute('UPDATE lease SET expiry=expiry+1 WHERE id=?', (other,))

        with (patch.object(desk.upstream, 'terminal_step', return_value=False),
              patch.object(prepare_grant.own_publication, 'find_open', return_value=None),
              patch.object(research_signal, 'artifact', side_effect=load),
              patch.object(research_signal, '_local_git', side_effect=local_git),
              ThreadPoolExecutor(max_workers=2) as executor):
            future = executor.submit(prepare_grant.prepare_research, signal['unit'],
                                     expected_lease=lease, work=self.work, clock=lambda: NOW)
            try:
                self.assertTrue(loading.wait(5))
                executor.submit(touch_other).result(timeout=2)
                loaded.set()
                self.assertTrue(checking.wait(5))
                executor.submit(touch_other).result(timeout=2)
                with (self.work / 'upstream-fetch.lock').open() as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                loaded.set()
                checked.set()
            self.assertEqual(future.result(timeout=5), {'state': 'research-queued'})

    def test_landed_research_queues_only_one_exact_other_release(self):
        signal, lease, _, source = self.research_grant()
        other = self.grant(43)
        target = self.base / signal['path']
        target.parent.mkdir()
        target.write_bytes(source)
        self.import_commit()
        with (patch.object(desk.upstream, 'terminal_step', return_value=False),
              patch.object(prepare_grant.own_publication, 'find_open', return_value=None)):
            result = prepare_grant.prepare_research(
                signal['unit'], expected_lease=lease, work=self.work, clock=lambda: NOW)
            self.assertEqual(result, {'state': 'research-landed-release'})
            with self.assertRaises(prepare_grant.Ineligible):
                prepare_grant.prepare_research(
                    signal['unit'], expected_lease=lease, work=self.work, clock=lambda: NOW)
        with desk.writer(self.work) as db:
            queued, = db.execute('SELECT lease,reason,program FROM release_queue').fetchall()
            self.assertEqual(tuple(queued), (lease, 'other', None))
            self.assertIsNone(db.execute('SELECT closed FROM lease WHERE id=?', (other,)).fetchone()[0])
            self.assertFalse(desk._has_lead_jobs(db))
        self.assertFalse((self.work / 'runs').exists())

    def test_research_unconfirmed_landing_keeps_custody(self):
        signal, lease, _, source = self.research_grant()
        target = self.base / signal['path']
        target.parent.mkdir()
        target.symlink_to('../Meta/Sibling.lean')
        self.import_commit()

        def prepare():
            return prepare_grant.prepare_research(
                signal['unit'], expected_lease=lease, work=self.work, clock=lambda: NOW)

        with (patch.object(desk.upstream, 'terminal_step', return_value=False),
              patch.object(prepare_grant.own_publication, 'find_open', return_value=None) as publication):
            with self.assertRaises(prepare_grant.Ineligible):
                prepare()  # Exact name, but only a link to an unrelated file.
            target.unlink()
            target.write_bytes(source)
            pin = self.import_commit()
            local_git = research_signal._local_git

            def unavailable(base, *args, **kwargs):
                if args[0] == 'ls-tree' and args[3] == pin:
                    raise subprocess.TimeoutExpired('ls-tree', 2)
                return local_git(base, *args, **kwargs)

            with (patch.object(research_signal, '_local_git', side_effect=unavailable),
                  self.assertRaises(prepare_grant.Ineligible)):
                prepare()
            with (patch.object(research_signal, '_pin_accepted', return_value=False),
                  self.assertRaises(prepare_grant.Ineligible)):
                prepare()
            publication.side_effect = prepare_grant.own_publication.Unverified('unavailable')
            with self.assertRaisesRegex(prepare_grant.Ineligible, 'unverified publication'):
                prepare()

            def disarm(*_):
                with desk._local_writer(self.work) as db:
                    db.execute('UPDATE intake SET armed=0')

            publication.side_effect = disarm
            with self.assertRaisesRegex(prepare_grant.Ineligible, 'disarmed'):
                prepare()
        with desk.writer(self.work) as db:
            self.assertIsNone(db.execute('SELECT 1 FROM release_queue').fetchone())
            self.assertIsNone(db.execute('SELECT closed FROM lease WHERE id=?', (lease,)).fetchone()[0])
            self.assertFalse(desk._has_lead_jobs(db))
        self.assertFalse((self.work / 'runs').exists())

    def test_research_target_present_at_proof_pin_is_stale_not_landed(self):
        signal, lease, _, _ = self.research_grant(stale=True)
        (self.modules / 'Sibling.lean').write_text('def sibling := 2\n')
        self.import_commit()
        with (patch.object(desk.upstream, 'terminal_step', return_value=False),
              patch.object(prepare_grant.own_publication, 'find_open', return_value=None),
              self.assertRaises(prepare_grant.Ineligible)):
            prepare_grant.prepare_research(
                signal['unit'], expected_lease=lease, work=self.work, clock=lambda: NOW)
        with desk.writer(self.work) as db:
            self.assertIsNone(db.execute('SELECT 1 FROM release_queue').fetchone())
            self.assertFalse(desk._has_lead_jobs(db))
        self.assertFalse((self.work / 'runs').exists())

    def test_research_landing_with_new_upstream_stop_keeps_custody(self):
        signal, lease, _, source = self.research_grant()
        target = self.base / signal['path']
        target.parent.mkdir()
        target.write_bytes(source)
        self.import_commit()

        def publish_stop(*_):
            (self.base / 'STOP').write_text('offline fixture\n')
            self.git('add', 'STOP')
            self.import_commit()

        with (patch.object(desk.upstream, 'terminal_step', return_value=False),
              patch.object(prepare_grant.own_publication, 'find_open', side_effect=publish_stop),
              self.assertRaisesRegex(prepare_grant.Ineligible, 'STOP')):
            prepare_grant.prepare_research(
                signal['unit'], expected_lease=lease, work=self.work, clock=lambda: NOW)
        with desk.writer(self.work) as db:
            self.assertEqual(desk._latched_stop(db), self.git('rev-parse', 'HEAD'))
            self.assertIsNone(db.execute('SELECT 1 FROM release_queue').fetchone())
            self.assertFalse(desk._has_lead_jobs(db))
        self.assertFalse((self.work / 'runs').exists())

    def test_invalid_research_does_not_fall_back_or_change_lease_fences(self):
        signal, lease, receipt, source = self.research_grant()
        gap = signal['unit']
        with self.assertRaises(prepare_grant.Ineligible):
            prepare_grant.prepare(gap, None, None, expected_lease=lease, work=self.work, clock=lambda: NOW)
        with self.assertRaises(prepare_grant.Ineligible):
            prepare_grant.prepare_research(gap, expected_lease=str(UUID(int=99)), work=self.work, clock=lambda: NOW)
        ledger = self.work / 'research-receipts' / 'received.sqlite3'
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute('UPDATE received SET source=?', (b'!' + source[1:],))
        with self.assertRaisesRegex(prepare_grant.Ineligible, 'artifact'):
            prepare_grant.prepare_research(gap, expected_lease=lease, work=self.work, clock=lambda: NOW)
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute('UPDATE received SET source=?', (source,))
        with desk._local_writer(self.work) as db:
            original = db.execute('SELECT header FROM research_intake').fetchone()[0]
            db.execute('UPDATE research_intake SET header=?', (original + b' ',))
        with self.assertRaisesRegex(prepare_grant.Ineligible, 'artifact'):
            prepare_grant.prepare_research(gap, expected_lease=lease, work=self.work, clock=lambda: NOW)
        with desk._local_writer(self.work) as db:
            db.execute('UPDATE research_intake SET header=?', (original,))
            tampered = json.loads(receipt)
            tampered['gap']['imports'].reverse()
            wrong = research_signal.canonical(tampered)
            request = db.execute('SELECT id FROM request').fetchone()[0]
            evidence = dict(outcome='reply', status=200, request=request, action='next', gap=gap,
                            handle=desk.HANDLE, lease=None, body=json.loads(receipt))
            db.execute('UPDATE request SET body=?, evidence=?', (wrong, json.dumps(evidence)))
        with self.assertRaisesRegex(prepare_grant.Ineligible, 'binding'):
            prepare_grant.prepare_research(gap, expected_lease=lease, work=self.work, clock=lambda: NOW)
        with desk._local_writer(self.work) as db:
            db.execute('UPDATE lease SET receipt=?', (wrong,))
        with self.assertRaisesRegex(prepare_grant.Ineligible, 'artifact'):
            prepare_grant.prepare_research(gap, expected_lease=lease, work=self.work, clock=lambda: NOW)
        with desk.writer(self.work) as db:
            self.assertEqual(tuple(db.execute('SELECT id,expiry,closed FROM lease').fetchone()),
                             (lease, NOW + 300, None))
            self.assertEqual(db.execute('SELECT lease FROM research_intake').fetchone()[0], lease)
            for table in ('release_queue', 'dispatched'):
                self.assertIsNone(db.execute(f'SELECT 1 FROM {table}').fetchone())
            self.assertFalse(desk._has_lead_jobs(db))
            self.assertFalse(native_dispatch._has_table(db))
        self.assertFalse((self.work / 'runs').exists())
        self.assertEqual(self.status()['held'][0]['state'], 'research-staged')

    def test_unsupported_receipt_mode_retains_redacted_fault_without_a_binding(self):
        lease = self.grant(1, kind='private-fixture-kind')
        self.arm()
        with self.sweep() as sweep:
            sweep.step()
            self.drain(sweep)
        self.assertEqual(self.calls, [])
        line, = self.messages
        self.assertTrue(line.startswith(f'dispatch fault {GAP} '))
        details = json.loads(line.split(' ', 3)[3])
        expected = {'phase': 'receipt', 'cause': 'unsupported_checker_mode'}
        self.assertEqual(details | {'run': None}, expected | {'run': None})
        self.assertEqual(json.loads((Path(details['run']) / 'prepare-fault.json').read_text()), expected)
        self.assertNotIn(lease, line)
        self.assertNotIn('private-fixture-kind', line)
        with self.assertRaisesRegex(desk.DeskError, 'no operator completion binding'):
            lifecycle.mount_token(self.work, Path(details['run']))

    def test_prepares_without_notice_and_reannounces_existing_binding_on_restart(self):
        lease = self.grant(1)
        self.arm()
        # A desk request may hold this lock while the local grant is visible.
        with desk.writer(self.work), self.sweep() as sweep:
            sweep.step()
            self.drain(sweep)
            sweep.step()
        self.assertEqual(self.calls, [(GAP, lease)])
        row, = self.status()['held']
        self.assertEqual((row['state'], row['ref'], row['dispatched']), ('ready', BASE, False))
        run = Path(row['run'])
        capability = lifecycle.mount_token(self.work, run)
        line, = self.messages
        self.assertTrue(line.startswith(f'dispatch ready {GAP} '), line)
        self.assertEqual(json.loads(line.split(' ', 3)[3]), {'run': str(run), 'ref': BASE})
        with self.sweep() as restarted:
            restarted.step()
            restarted.step()
            self.assertEqual(restarted.in_flight, {})
        self.assertEqual(self.messages, [line, line])
        with prepare_grant.ownership(self.work), self.assertRaises(prepare_grant.Ineligible):
            prepare_grant.prepare(GAP, None, None, work=self.work, clock=lambda: NOW)
        self.assertEqual(self.calls, [(GAP, lease)])
        self.assertEqual(lifecycle.mount_token(self.work, run), capability)
        self.assertNotIn(lease, json.dumps([self.messages, self.status()]))
        self.assertNotIn(capability, json.dumps([self.messages, self.status()]))

    def test_wait_ready_recovers_unannounced_binding_until_acknowledged(self):
        lease = self.grant(1)
        self.arm()
        run = self.work / 'runs' / 'unannounced'
        (run / 'scratch').mkdir(parents=True)
        output = io.StringIO()

        def wait_for_preparation(_delay):
            lifecycle.issue(self.work, GAP, lease, run, BASE, now=NOW)

        # No sweep notices at all: the consumer must see the committed binding.
        with (patch.object(dispatch_sweep.time, 'sleep', side_effect=wait_for_preparation),
              redirect_stdout(output)):
            self.assertEqual(dispatch_sweep.main(['wait-ready'], work=self.work, clock=lambda: NOW), 0)
        wake = json.loads(output.getvalue())
        self.assertEqual(wake['state'], 'ready')
        self.assertEqual([(row['gap'], row['run'], row['ref']) for row in wake['ready']], [(GAP, str(run), BASE)])
        self.assertNotIn(lease, output.getvalue())
        self.assertFalse(self.status()['held'][0]['dispatched'])

        # A fresh operator gets the same ready work without waiting for an edge.
        self.assertEqual(dispatch_sweep._wait_ready(self.work, lambda: NOW), wake)

        def pause_intake(_delay):
            with desk._local_writer(self.work) as db:
                db.execute('UPDATE intake SET armed=0')

        with desk._local_writer(self.work) as db:
            desk._ack_dispatch(db, GAP, NOW, run=str(run))
        with patch.object(dispatch_sweep.time, 'sleep', side_effect=pause_intake):
            self.assertEqual(dispatch_sweep._wait_ready(self.work, lambda: NOW), {'state': 'paused', 'ready': []})

    def test_stop_hides_ready_and_prevents_manual_or_automatic_preparation(self):
        lease = self.grant(1)
        other = 'L-meta-43'
        self.grant(2, other)
        self.arm()
        run = self.work / 'runs' / 'before-stop'
        (run / 'scratch').mkdir(parents=True)
        lifecycle.issue(self.work, GAP, lease, run, BASE, now=NOW)
        stopped = desk.upstream.Accepted('d' * 40, True)
        with patch.object(desk.upstream, 'accepted', return_value=stopped), self.sweep() as sweep:
            sweep.step()
            self.assertEqual(sweep.in_flight, {})
            self.assertEqual(self.calls, [])
            self.assertEqual(self.messages, [])
            status = self.status()
            self.assertEqual((status['upstream_stop'], status['intake_armed']), (stopped.sha, False))
            self.assertEqual([(row['gap'], row['state']) for row in status['held']], [(GAP, 'paused'), (other, 'paused')])
            self.assertEqual(dispatch_sweep._wait_ready(self.work, lambda: NOW), {'state': 'paused', 'ready': []})
            with self.assertRaisesRegex(prepare_grant.Ineligible, 'upstream STOP'):
                prepare_grant.prepare(other, None, None, work=self.work, clock=lambda: NOW)
        self.assertEqual(self.status()['upstream_stop'], stopped.sha)
        self.assertEqual(self.status()['held'][0]['run'], str(run))

    def test_stop_while_preparing_has_no_ready_binding(self):
        self.grant(1)
        self.arm()
        stopped = desk.upstream.Accepted('d' * 40, True)
        accepted = None

        def prepare_and_stop(gap, run):
            nonlocal accepted
            accepted = stopped
            return self.ready_files(gap, run)

        self.do_prepare = prepare_and_stop
        with patch.object(desk.upstream, 'accepted', side_effect=lambda work: accepted), self.sweep() as sweep:
            sweep.step()
            self.drain(sweep)
            self.assertEqual(self.status()['held'][0]['state'], 'paused')
            self.assertNotIn('run', self.status()['held'][0])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.messages, [])

    def test_does_not_prepare_disarmed_standby_expired_queued_or_pending(self):
        expired, queued, pending = ('L-meta-1', 'L-meta-2', 'L-meta-3')
        self.grant(1, expired, expiry=NOW)
        self.grant(2, queued)
        pending_lease = self.grant(3, pending)
        with desk._local_writer(self.work) as db:
            desk._queue_release(db, queued, 'out_of_time', None, NOW)
            self.pending(db, pending, pending_lease)
        with self.sweep() as sweep:
            sweep.step()
            self.assertEqual(sweep.in_flight, {})
            self.grant(4)  # This would be eligible except for disarm/standby.
            sweep.step()
            self.assertEqual(sweep.in_flight, {})
            self.arm()
            self.authority.unlink()
            sweep.step()
            sweep.step()
            self.assertEqual(sweep.in_flight, {})
        self.assertEqual(self.calls, [])
        self.assertFalse((self.work / 'runs').exists())
        self.assertEqual(self.messages, [f'dispatch expired-held {expired}',
                                         f'dispatch queued-release {queued}', 'dispatch standby'])
        self.assertEqual(self.status(), {'authority': 'standby', 'intake_armed': False,
                                         'upstream_stop': None, 'held': []})
        self.authority.write_text(json.dumps(self.auth))
        self.authority.chmod(0o600)
        with self.sweep() as sweep:
            sweep.step()
            self.drain(sweep)
        self.assertEqual(self.calls, [(GAP, str(UUID(int=4)))])
        states = {row['gap']: row['state'] for row in self.status()['held']}
        self.assertEqual(states, {expired: 'expired-held', queued: 'fenced', pending: 'fenced', GAP: 'ready'})

    def test_reoffer_between_snapshot_and_admission_does_not_prepare_wrong_generation(self):
        old = self.grant(1)
        self.arm()
        with self.sweep(workers=1) as sweep:
            gate = Event()
            blocker = sweep.executor.submit(gate.wait)
            try:
                sweep.step()  # The snapshot nominates old, but its worker has not started.
                old_attempt = sweep.in_flight[old]
                with desk._local_writer(self.work) as db:
                    self.pending(db, GAP, old)
                    desk.close_lease(db, {'gap': GAP, 'lease': old}, 'gone')
                new = self.grant(2)
            finally:
                gate.set()
            blocker.result(timeout=5)
            self.assertIsInstance(old_attempt.exception(timeout=5), prepare_grant.Ineligible)
            self.assertEqual(self.calls, [])
            sweep.step()  # Pending for old on the same gap does not fence new.
            self.drain(sweep)
        self.assertEqual(self.calls, [(GAP, new)])
        self.assertEqual(self.status()['held'][0]['state'], 'ready')

    def test_accepted_preflight_cannot_queue_release_for_a_reoffer(self):
        old = self.grant(1)
        self.arm()
        started, resume = Event(), Event()

        def accepted(gap, run):
            started.set()
            if not resume.wait(5):
                raise TimeoutError('fixture waited for reoffer')
            return BASE, True

        self.do_prepare = accepted
        with self.sweep(workers=1) as sweep:
            try:
                sweep.step()
                self.assertTrue(started.wait(5))
                attempt = sweep.in_flight[old]
                with desk._local_writer(self.work) as db:
                    desk.close_lease(db, {'gap': GAP, 'lease': old}, 'gone')
                new = self.grant(2)
                self.do_prepare = self.ready_files
            finally:
                resume.set()
            self.assertIsInstance(attempt.exception(timeout=5), prepare_grant.Ineligible)
            sweep.step()
            self.drain(sweep)
        self.assertEqual(self.calls, [(GAP, old), (GAP, new)])
        self.assertEqual(self.status()['held'][0]['state'], 'ready')
        with desk._local_writer(self.work) as db:
            self.assertIsNone(db.execute('SELECT 1 FROM release_queue').fetchone())

    def test_pending_action_after_accepted_preflight_still_fences_closeout(self):
        lease = self.grant(1)
        self.arm()

        def accepted(gap, run):
            with desk._local_writer(self.work) as db:
                self.pending(db, gap, lease)
            return BASE, True

        self.do_prepare = accepted
        with self.sweep() as sweep:
            sweep.step()
            self.assertIsInstance(sweep.in_flight[lease].exception(timeout=5), prepare_grant.Ineligible)
            sweep.step()
        held = self.status()['held'][0]
        self.assertEqual((held['state'], held['pending_action'], held['release']), ('fenced', True, None))

    def test_manual_accepted_preparation_only_reports_evidence(self):
        self.grant(1)
        self.do_prepare = lambda gap, run: (BASE, True)
        with prepare_grant.ownership(self.work):
            result = prepare_grant.prepare(GAP, None, None, work=self.work, clock=lambda: NOW)
        self.assertEqual(result['state'], 'settled')
        held = self.status()['held'][0]
        self.assertEqual((held['state'], held['release']), ('unprepared', None))

    def import_repo(self):
        self.base = self.work / 'proofs'
        self.base.mkdir()
        self.git('init', '-q', '--object-format=sha1', '--template=')
        self.modules = self.base / 'lean/PEqualNP/Meta'
        self.modules.mkdir(parents=True)
        (self.modules / 'Sibling.lean').write_text('def sibling := 1\n')
        return self.import_commit()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.base, *args]).decode().strip()

    def import_commit(self):
        self.git('add', 'lean')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net', 'commit', '-qm', 'pin')
        ref = self.git('rev-parse', 'HEAD')
        self.git('update-ref', 'refs/remotes/upstream/main', ref)
        return ref

    @contextmanager
    def real_import_preflight(self, pin, after_race=lambda: None):
        run_command = subprocess.run

        def command(args, *rest, **options):
            if args[1] == prepare_grant.ROOT / 'race.py':
                configure = ('import sys; from pathlib import Path; import race; '
                             'race.BASE = Path(sys.argv.pop(1)); race.main()')
                result = run_command([sys.executable, '-B', '-c', configure, self.base, *args[2:]],
                                     *rest, **options)
                after_race()
                return result
            if args[1] in (prepare_grant.ROOT / 'brief.py', prepare_grant.ROOT / 'proof.sh'):
                # Runtime attachment and brief rendering are outside this token/commit probe.
                return subprocess.CompletedProcess(args, 0)
            return run_command(args, *rest, **options)

        with (patch.object(prepare_grant, '_prepare_files', wraps=self.prepare_files),
              patch.object(prepare_grant, '_fetch_pin', return_value=pin),
              patch.object(subprocess, 'run', side_effect=command)):
            yield

    def test_listed_import_blocks_only_exact_automatic_generation(self):
        self.import_repo()
        (self.modules / 'Link.lean').symlink_to('Sibling.lean')
        (self.modules.parent / 'Alias').symlink_to('Meta')
        pin = self.import_commit()
        imports = ['PEqualNP.Meta.Missing', 'PEqualNP.Meta.Link', 'PEqualNP.Alias.Sibling']
        lease = self.grant(1, kind='prove', imports=imports)
        with prepare_grant.ownership(self.work), self.real_import_preflight(pin):
            manual = prepare_grant.prepare(GAP, None, None, work=self.work, clock=lambda: NOW)
        self.assertEqual(manual['state'], 'import-blocked')
        self.assertEqual(self.status()['held'][0]['state'], 'unprepared')
        self.arm()
        with self.real_import_preflight(pin), self.sweep() as sweep:
            sweep.step()
            result = sweep.in_flight[lease].result(timeout=5)
            self.drain(sweep)
        run = Path(result['run'])
        report = json.loads((run / 'race-dispatch.json').read_text())
        self.assertEqual(report['blocked_imports'], {
            'PEqualNP.Meta.Missing': 'missing', 'PEqualNP.Meta.Link': 'not-plain',
        })
        self.assertFalse((run / 'tree').exists())
        self.assertTrue(any(line.startswith(f'dispatch import-blocked {GAP} ') for line in self.messages))
        with desk._local_writer(self.work) as db:
            queued, = db.execute('SELECT lease, reason, program FROM release_queue')
            self.assertEqual(tuple(queued), (lease, 'other', None))
            self.assertFalse(desk._has_lead_jobs(db))
            self.assertIsNone(db.execute('SELECT 1 FROM request').fetchone())
            receipt = json.loads(db.execute('SELECT receipt FROM lease WHERE id=?', (lease,)).fetchone()[0])
            self.assertEqual((receipt['gap']['imports'], receipt['lease']['terms']), (imports, {'kind': 'prove', 'level': 'solid'}))

    def test_obsolete_import_pin_cannot_release_and_repaired_pin_prepares(self):
        before = self.import_repo()
        lease = self.grant(1, imports=['PEqualNP.Meta.Repaired'])
        self.arm()
        (self.modules / 'Repaired.lean').write_text('def repaired := 1\n')
        after = self.import_commit()
        with self.real_import_preflight(before), self.sweep() as sweep:
            sweep.step()
            error = sweep.in_flight[lease].exception(timeout=5)
            self.assertIsInstance(error, prepare_grant.Ineligible)
            self.assertIn('pin changed', str(error))
        self.assertEqual(self.status()['held'][0]['state'], 'unprepared')
        with self.real_import_preflight(after), self.sweep() as sweep:
            sweep.step()
            self.drain(sweep)
        ready = self.status()['held'][0]
        self.assertEqual((ready['state'], ready['ref'], ready['release']), ('ready', after, None))

    def test_listed_import_does_not_settle_a_pending_action(self):
        pin = self.import_repo()
        lease = self.grant(1, imports=['PEqualNP.Meta.Missing'])
        self.arm()

        def pending_after_evidence():
            with desk._local_writer(self.work) as db:
                self.pending(db, GAP, lease)

        with self.real_import_preflight(pin, pending_after_evidence), self.sweep() as sweep:
            sweep.step()
            self.assertIsInstance(sweep.in_flight[lease].exception(timeout=5), prepare_grant.Ineligible)
        held = self.status()['held'][0]
        self.assertEqual((held['state'], held['pending_action'], held['release']), ('fenced', True, None))

    def test_unavailable_pinned_tree_cannot_be_used_as_missing_import(self):
        pin = self.import_repo()
        lease = self.grant(1, imports=['PEqualNP.Meta.Missing'])
        self.arm()
        tree = self.git('rev-parse', f'{pin}^{{tree}}')
        (self.base / '.git/objects' / tree[:2] / tree[2:]).unlink()
        with self.real_import_preflight(pin), self.sweep() as sweep:
            sweep.step()
            error = sweep.in_flight[lease].exception(timeout=5)
            self.assertIsInstance(error, prepare_grant.PreparationFault)
            self.assertEqual(error.phase, 'race')
            self.drain(sweep)
        self.assertTrue(any(line.startswith(f'dispatch fault {GAP} ') for line in self.messages))
        self.assertIsNone(self.status()['held'][0]['release'])

    def test_independent_in_flight_and_release_during_preparation(self):
        first = self.grant(1)
        second_gap = 'L-meta-43'
        second = self.grant(2, second_gap)
        self.arm()
        started, gate = Event(), Event()

        def files(gap, run):
            if gap == GAP:
                started.set()
                if not gate.wait(10):
                    raise TimeoutError('fixture waited for first preparation')
            return self.ready_files(gap, run)

        self.do_prepare = files
        with self.sweep() as sweep:
            try:
                sweep.step()
                self.assertTrue(started.wait(5))
                first_attempt, second_attempt = sweep.in_flight[first], sweep.in_flight[second]
                self.assertEqual(second_attempt.result(timeout=5)['state'], 'ready')
                sweep.step()
                self.assertIs(sweep.in_flight[first], first_attempt)
                self.assertFalse(first_attempt.done())
                self.assertTrue(any(line.startswith(f'dispatch ready {second_gap} ') for line in self.messages))
                with desk._local_writer(self.work) as db:
                    desk._queue_release(db, GAP, 'out_of_time', None, NOW)
            finally:
                gate.set()
            self.assertIsInstance(first_attempt.exception(timeout=5), prepare_grant.Ineligible)
            sweep.step()
        self.assertCountEqual(self.calls, [(GAP, first), (second_gap, second)])
        self.assertIn(f'dispatch queued-release {GAP}', self.messages)
        self.assertFalse(any(line.startswith(f'dispatch ready {GAP} ') for line in self.messages))
        self.assertNotIn('run', self.status()['held'][0])

    def test_preparation_batch_reuses_one_fresh_pin_but_checks_each_receipt(self):
        first = self.grant(1)
        second_gap, later_gap = 'L-meta-43', 'L-meta-44'
        second = self.grant(2, second_gap)
        self.arm()
        entered_fetch, release_fetch, in_second_race, release_race = (Event() for _ in range(4))
        next_pin = 'b' * 40
        fetched, races = [], []
        run_command = subprocess.run

        def fetch(timeout):
            self.assertGreater(timeout, 0)
            fetched.append(timeout)
            if len(fetched) == 1:
                entered_fetch.set()
                if not release_fetch.wait(5):
                    raise TimeoutError('fixture waited for release of the batch fetch')
                return BASE
            return next_pin

        def checkout(base, tree, ref, gap, remaining):
            tree.mkdir()
            return 'sparse'

        def command(args, *rest, **options):
            script = Path(args[1]).name if len(args) > 1 and isinstance(args[1], Path) else None
            if script == 'race.py':
                posted, token = brief.receipt_fields(Path(args[args.index('--receipt') + 1]))
                races.append((posted['id'], token, args[args.index('--ref') + 1]))
                present = token == second
                if present:
                    in_second_race.set()
                    if not release_race.wait(5):
                        raise TimeoutError('fixture waited for release of the second race')
                options['stdout'].write(json.dumps({'present': present}).encode())
            elif script not in ('proof.sh', 'brief.py'):
                return run_command(args, *rest, **options)

        with (patch.object(prepare_grant, '_prepare_files', wraps=self.prepare_files),
              patch.object(prepare_grant, '_fetch_pin', side_effect=fetch),
              patch.object(prepare_grant, '_checkout', side_effect=checkout),
              patch.object(subprocess, 'run', side_effect=command),
              self.sweep() as sweep):
            try:
                sweep.step()
                self.assertTrue(entered_fetch.wait(5))
                self.assertEqual({row['state'] for row in self.status()['held']}, {'unprepared'})
                release_fetch.set()
                self.assertTrue(in_second_race.wait(5))
                ready = sweep.in_flight[first].result(timeout=5)
                sweep.step()
                self.assertFalse(sweep.in_flight[second].done())
                states = {row['gap']: row['state'] for row in self.status()['held']}
                self.assertEqual(states, {GAP: 'ready', second_gap: 'unprepared'})
                self.assertEqual(len(fetched), 1)
            finally:
                release_fetch.set()
                release_race.set()
            settled = sweep.in_flight[second].result(timeout=5)
            self.assertEqual((ready['ref'], settled['ref'], settled['state']), (BASE, BASE, 'settled'))
            records = [json.loads((Path(job['run']) / 'prepare-timings.json').read_text()) for job in (ready, settled)]
            self.assertTrue(all({'fetch_batch_wait', 'race'} <= record.keys() for record in records))
            self.assertEqual(sum('fetch' in record for record in records), 1)

            later = self.grant(3, later_gap)
            sweep.step()
            independent = sweep.in_flight[later].result(timeout=5)
            self.assertEqual(independent['ref'], next_pin)
            record = json.loads((Path(independent['run']) / 'prepare-timings.json').read_text())
            self.assertIn('fetch', record)
            self.assertNotIn('fetch_batch_wait', record)
            self.assertEqual(len(fetched), 2)
        self.assertCountEqual(races, [(GAP, first, BASE), (second_gap, second, BASE), (later_gap, later, next_pin)])

    def test_preparation_batch_does_not_share_failed_fetch(self):
        batch_pin = dispatch_sweep._BatchPin(self.work)

        def timed(_, function, *args, **kwargs):
            return function(*args, **kwargs)

        with patch.object(prepare_grant, '_fetch_pin', side_effect=[TimeoutError(), BASE]) as fetch:
            with self.assertRaises(TimeoutError):
                batch_pin(lambda: 1, timed)
            self.assertEqual(batch_pin(lambda: 1, timed), BASE)
            self.assertEqual(batch_pin(lambda: 1, timed), BASE)
        self.assertEqual(fetch.call_count, 2)

    def test_queued_pending_then_stranded_decisions_are_deduped(self):
        lease = self.grant(1)
        run = self.work / 'runs' / 'prepared'
        (run / 'scratch').mkdir(parents=True)
        capability = lifecycle.issue(self.work, GAP, lease, run, BASE, now=NOW)
        with desk._local_writer(self.work) as db:
            desk._ack_dispatch(db, GAP, NOW, run=str(run))
        lifecycle.finish(self.work, capability, 'missing_lemma', 'offline fixture', now=NOW)
        self.arm()
        with self.sweep() as sweep:
            sweep.step()
            with desk._local_writer(self.work) as db:
                db.execute('DELETE FROM release_queue WHERE lease=?', (lease,))
                self.pending(db, GAP, lease, action='release')
            sweep.step()
            sweep.step()
            with desk._local_writer(self.work) as db:
                db.execute("UPDATE request SET outcome='not_applied' WHERE lease=?", (lease,))
            sweep.step()
            sweep.step()
            row, = self.status()['held']
            self.assertEqual((row['state'], row['release']), ('dispatched', 'stranded-decision'))
            with desk._local_writer(self.work) as db:
                db.execute("UPDATE lead_job SET phase='submitted',reason='submitted',pr=1 WHERE lease=?", (lease,))
            sweep.step()
            sweep.step()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.messages, [f'dispatch queued-release {GAP}', f'dispatch pending-release {GAP}',
                                         f'dispatch stranded-decision {GAP} {{"decision":"release"}}',
                                         f'dispatch stranded-decision {GAP} {{"decision":"submitted"}}'])

    def test_settled_and_fault_do_not_retry_or_disclose_exception(self):
        bad = 'L-meta-43'
        lease = self.grant(1)
        other = self.grant(2, bad)
        self.arm()
        secret = 'must not log ' + other

        def files(gap, run):
            if gap == bad:
                raise ValueError(secret)
            return BASE, True

        self.do_prepare = files
        with self.sweep() as sweep:
            sweep.step()
            self.drain(sweep)
            sweep.step()
        self.assertCountEqual(self.calls, [(GAP, lease), (bad, other)])
        self.assertCountEqual(
            [line.split(' ', 3)[:3] for line in self.messages],
            [['dispatch', 'settled', GAP], ['dispatch', 'queued-release', GAP], ['dispatch', 'fault', bad]],
        )
        self.assertNotIn(secret, '\n'.join(self.messages))
        self.assertNotIn(other, '\n'.join(self.messages))
        self.assertEqual({row['gap']: row['state'] for row in self.status()['held']},
                         {GAP: 'fenced', bad: 'unprepared'})
        with desk._local_writer(self.work) as db:
            queue = db.execute('SELECT lease,reason,program FROM release_queue').fetchall()
            self.assertEqual([tuple(row) for row in queue], [(lease, 'other', None)])
            self.assertIsNone(db.execute('SELECT 1 FROM dispatched').fetchone())
            self.assertIsNone(db.execute('SELECT 1 FROM request').fetchone())

    def test_status_never_owns_prep_and_second_watcher_is_refused(self):
        self.assertEqual(self.status(), {'authority': 'authorized', 'intake_armed': False,
                                         'upstream_stop': None, 'held': []})
        self.assertFalse((self.work / 'desk').exists())
        with prepare_grant.ownership(self.work):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(dispatch_sweep.main(['watch'], work=self.work, clock=lambda: NOW), 1)
            self.assertTrue(output.getvalue().startswith('dispatch fault '))
            self.assertNotIn('dispatch sweep ready', output.getvalue())
            self.assertEqual(self.status()['held'], [])


@unittest.skipUnless(shutil.which('git'), 'local Git required')
class PreparedWorkspace(unittest.TestCase):
    example = 'lean/PEqualNP/Outside/L_meta_31.lean'
    candidate = 'lean/PEqualNP/Outside/L_meta_42.lean'

    def setUp(self):
        scratch = desk.WORK / 'verify' / 'dispatch-sweep'
        scratch.mkdir(parents=True, exist_ok=True)
        fixture = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.base = self.root / 'base'
        self.base.mkdir()
        self.git('init', '-q', '--object-format=sha1')
        (self.base / 'lean').mkdir()
        (self.base / 'lean/lean-toolchain').write_text('fixture\n')

    def git(self, *args, tree=None):
        return subprocess.check_output(['git', '-C', tree or self.base,
                                        '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net', *args])

    def commit_example(self, statement):
        source = self.base / self.example
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(f'theorem PEqualNP.Outside.L_meta_31 : {statement} := by rfl\n')
        self.git('add', 'lean')
        self.git('commit', '-qm', 'accepted fixture')
        return self.git('rev-parse', 'HEAD').decode().strip()

    def test_fetch_pin_releases_shared_lock_while_detached_git_child_is_alive(self):
        accepted = self.commit_example('2 = 2')
        work = self.root / '.workdir'
        work.mkdir()
        cache = work / 'proofs'
        cache.mkdir()
        self.git('init', '-q', '--object-format=sha1', tree=cache)
        self.git('update-ref', 'refs/heads/main', accepted)
        self.git('remote', 'add', 'upstream', self.base, tree=cache)
        shutil.copyfile(prepare_grant.ROOT / 'proof.sh', self.root / 'proof.sh')

        # A helper that outlives Git and inherits any open descriptors, while
        # the actual file-transport fetch still updates the exact accepted ref.
        trap_lock = self.root / 'helper-live.lock'
        fifo = self.root / 'helper-stop'
        os.mkfifo(fifo)
        gate = os.open(fifo, os.O_RDWR)
        self.addCleanup(os.close, gate)
        git = shutil.which('git')
        proxy = self.root / 'git'
        proxy.write_text(f'#!{sys.executable}\n'
                         'import subprocess, sys, os\n'
                         "if 'fetch' in sys.argv[1:]:\n"
                         "    code = 'import fcntl,sys; gate=open(sys.argv[2]); lock=open(sys.argv[1],\"w\"); fcntl.flock(lock,fcntl.LOCK_EX); print(\"ready\",flush=True); gate.readline()'\n"
                         '    child = subprocess.Popen([sys.executable, "-c", code, '
                         f'{str(trap_lock)!r}, {str(fifo)!r}], stdout=subprocess.PIPE, '
                         'stderr=subprocess.DEVNULL, start_new_session=True, close_fds=False)\n'
                         '    assert child.stdout.readline() == b"ready\\n"\n'
                         f'os.execv({git!r}, [{git!r}, *sys.argv[1:]])\n')
        proxy.chmod(0o700)
        try:
            with patch.object(prepare_grant, 'ROOT', self.root), patch.dict(os.environ, {
                    'PATH': f'{self.root}:{os.environ["PATH"]}', 'GIT_ALLOW_PROTOCOL': 'file'}):
                self.assertEqual(prepare_grant._fetch_pin(10), accepted)
            with trap_lock.open() as helper, (work / 'upstream-fetch.lock').open() as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(helper, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.git('rev-parse', 'refs/remotes/upstream/main', tree=cache).decode().strip(),
                             accepted)
        finally:
            os.write(gate, b'stop\n')

    def test_overlapping_fetches_share_only_successful_readback(self):
        self.git('symbolic-ref', 'HEAD', 'refs/heads/main')
        accepted = self.commit_example('2 = 2')
        work = self.root / '.workdir'
        cache = work / 'proofs'
        cache.mkdir(parents=True)
        self.git('init', '-q', '--object-format=sha1', tree=cache)
        self.git('remote', 'add', 'upstream', self.base, tree=cache)
        proof = self.root / 'proof.sh'
        shutil.copyfile(prepare_grant.ROOT / 'proof.sh', proof)

        ready = self.root / 'ready'
        attempts = self.root / 'attempts'
        fail_next = self.root / 'fail-next'
        os.mkfifo(ready)
        gate = os.open(ready, os.O_RDWR)
        self.addCleanup(os.close, gate)
        for tool in ('git', 'flock'):
            proxy = self.root / tool
            proxy.write_text(f'#!{sys.executable}\n'
                             'import os, sys\n'
                             'from pathlib import Path\n'
                             + (f'with open({str(ready)!r}, "wb", buffering=0) as gate:\n'
                                '    gate.write(b"x")\n' if tool == 'flock' else
                                "if 'fetch' in sys.argv[1:]:\n"
                                f'    with open({str(attempts)!r}, "a") as attempts:\n'
                                '        attempts.write("fetch\\n")\n'
                                f'    if (fault := Path({str(fail_next)!r})).exists():\n'
                                '        fault.unlink()\n'
                                '        sys.exit(17)\n')
                             + f'os.execv({shutil.which(tool)!r}, [sys.argv[0], *sys.argv[1:]])\n')
            proxy.chmod(0o700)
        env = {**os.environ, 'PATH': f'{self.root}:{os.environ["PATH"]}', 'GIT_ALLOW_PROTOCOL': 'file'}

        def fetches(count):
            children = []
            try:
                with (work / 'upstream-fetch.lock').open('ab') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    for _ in range(count):
                        child = subprocess.Popen(['bash', proof, 'fetch'], env=env,
                                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                 text=True, start_new_session=True)
                        children.append(child)
                        # Every caller took its entry snapshot before any fetch can run.
                        readable, _, _ = select.select([gate], [], [], 10)
                        self.assertTrue(readable, 'fetch did not reach the lock')
                        self.assertEqual(os.read(gate, 1), b'x')
                results = []
                for child in children:
                    stdout, stderr = child.communicate(timeout=10)
                    self.assertIn(child.returncode, (0, 17), stderr)
                    results.append((child.returncode, stdout.strip()))
                return results
            finally:
                for child in children:
                    if child.poll() is None:
                        try:
                            os.killpg(child.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    child.communicate()

        self.assertEqual(fetches(1), [(0, accepted)])
        self.assertEqual(fetches(5), [(0, accepted)] * 5)
        self.assertEqual(attempts.read_text().splitlines(), ['fetch'] * 2)

        newer = self.commit_example('3 = 3')
        fail_next.touch()
        self.assertCountEqual(fetches(2), [(17, ''), (0, newer)])
        self.assertEqual(attempts.read_text().splitlines(), ['fetch'] * 4)

        latest = self.commit_example('4 = 4')
        self.assertEqual(fetches(1), [(0, latest)])
        self.assertEqual(attempts.read_text().splitlines(), ['fetch'] * 5)
        self.assertEqual(self.git('rev-parse', 'refs/remotes/upstream/main', tree=cache).decode().strip(),
                         latest)

    def test_fetch_deadline_reaps_owned_lock_holder_but_preserves_child_exit(self):
        fifo = self.root / 'fetch-child-stop'
        os.mkfifo(fifo)
        gate = os.open(fifo, os.O_RDWR)
        self.addCleanup(os.close, gate)
        lock = self.root / 'fetch-child.lock'
        proof = self.root / 'proof.sh'
        proof.write_text(
            f'"{sys.executable}" -c \'import fcntl,sys; gate=open(sys.argv[2]); f=open(sys.argv[1],"w"); '
            'fcntl.flock(f,fcntl.LOCK_EX); print("lock holder ready",flush=True); '
            f'gate.readline()\' "{lock}" "{fifo}"\n')
        try:
            with patch.object(prepare_grant, 'ROOT', self.root):
                with self.assertRaises(subprocess.TimeoutExpired) as expired:
                    prepare_grant._fetch_pin(1)
                self.assertIn(b'lock holder ready', expired.exception.output or b'')
                subprocess.run(['flock', '-w', '2', lock, 'true'], check=True, timeout=3)
                proof.write_text('exit 124\n')
                with self.assertRaises(subprocess.CalledProcessError) as child_exit:
                    prepare_grant._fetch_pin(3)
                self.assertEqual(child_exit.exception.returncode, 124)
        finally:
            os.write(gate, b'stop\n')

    def test_sparse_workspace_preserves_pin_and_candidate_and_full_imports_keep_sources(self):
        first = self.commit_example('2 = 2')
        sparse, full = self.root / 'sparse', self.root / 'full'
        grant = {'file': self.candidate, 'imports': ['PEqualNP.Defs.Core']}
        prepare_grant._checkout(self.base, sparse, first, grant, lambda: 10)
        prepare_grant._checkout(self.base, full, first, {**grant, 'imports': ['PEqualNP.Outside.L_meta_31']},
                                lambda: 10)
        self.assertFalse((sparse / self.example).exists())
        self.assertTrue((sparse / 'lean/lean-toolchain').is_file())
        self.assertEqual(self.git('show', f'{first}:{self.example}', tree=sparse),
                         (full / self.example).read_bytes())
        path = sparse / self.candidate
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('-- frozen candidate\n')
        self.git('add', '--', self.candidate, tree=sparse)
        self.assertEqual(self.git('diff', '--cached', '--name-only', tree=sparse).decode().splitlines(),
                         [self.candidate])

    def test_declaration_cache_respects_exact_blob_changes_and_missing_sources(self):
        # Span multiple request groups, with a cold response larger than a pipe.
        parent = (self.base / self.example).parent
        parent.mkdir(parents=True)
        for i in range(40):
            name = f'L_fixture_{i:02}'
            proof = '--' + 'x' * 1_000_000 + '\n' if i == 0 else ''
            (parent / f'{name}.lean').write_text(
                f'theorem PEqualNP.Outside.{name}_helper : True := by trivial\n'
                f'theorem PEqualNP.Outside.{name} : {i} = {i} := by\n{proof}  rfl\n')
        old = self.commit_example('2 = 2')
        new = self.commit_example('3 = 3')
        cache = self.root / 'declarations.sqlite3'
        grant = {'file': self.candidate, 'statement': ' 3 = 3 '}
        brief.snapshot(self.base, old, grant, declaration_cache=cache)
        expected = brief.snapshot(self.base, new, grant, (self.example,))
        self.assertEqual(brief.snapshot(self.base, new, grant, (self.example,), declaration_cache=cache), expected)
        self.assertEqual(len(expected[2]), 41)
        self.assertTrue(expected[2][-1].same_text)
        self.assertTrue(all(example.line == 2 for example in expected[2] if 'L_fixture_' in example.path))
        with patch.object(brief, '_declaration', side_effect=AssertionError('warm cache reread a proof body')):
            self.assertEqual(brief.snapshot(self.base, new, grant, (self.example,), declaration_cache=cache), expected)
        oid = expected[3][self.example]
        (self.base / '.git/objects' / oid[:2] / oid[2:]).unlink()
        with self.assertRaisesRegex(brief.BriefError, 'blob unavailable locally'):
            brief.snapshot(self.base, new, grant, declaration_cache=cache)


if __name__ == '__main__':
    unittest.main()
