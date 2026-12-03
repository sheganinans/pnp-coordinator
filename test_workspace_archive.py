import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
import types
import unittest
from unittest.mock import patch

import checker_unit
import desk
import lifecycle
import lifecycle_publish
import workspace_archive as archive

scan_references = archive._references



class StoreFault(RuntimeError):
    pass


class WorkspaceArchive(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.work = Path(directory)
        self.base = self.work / 'proofs'
        self.base.mkdir()
        self.git(self.base, 'init', '-q', '--template=', '--object-format=sha1')
        (self.base / '.gitignore').write_text('/lean/.lake/\n')
        (self.base / 'lean').mkdir()
        (self.base / 'lean/Fixture.lean').write_text('-- base\n')
        donor = self.base / 'lean/PEqualNP/Outside/Imported.lean'
        donor.parent.mkdir(parents=True)
        donor.write_text('-- pinned import\n')
        self.git(self.base, 'add', '.')
        self.commit(self.base, 'accepted')
        self.pin = self.git(self.base, 'rev-parse', 'HEAD')
        self.git(self.base, 'update-ref', archive.UPSTREAM, self.pin)
        self.run_dir = self.work / 'runs/example'
        self.run_dir.mkdir(parents=True)
        (self.run_dir / 'work.md').write_text('# Retained work\n')
        (self.run_dir / 'brief.md').write_text('# Exact assigned statement\n')
        (self.run_dir / 'scratch').mkdir()
        (self.run_dir / 'scratch/salvage.log').write_text('private scratch is not archived')
        (self.run_dir / 'receipt.json').write_text('raw receipt is never opened')
        self.gap = 'L-meta-123'
        self.path = 'lean/PEqualNP/Outside/L_meta_123.lean'
        self.source = b'-- exact candidate\n'
        self.digest = hashlib.sha256(self.source).hexdigest()
        self.now = time.time()
        self.old = self.now - archive.RETENTION - 60
        self.lease = 'c1dfa26d-9c26-41bb-a0e3-27d955d35ee3'
        self.ready = {'ready_at': '2026-12-03T01:00:00Z', 'base': self.pin, 'gap': self.gap, 'mode': 'check',
                      'verifier': self.pin, 'path': self.path, 'statement_sha256': 'a' * 64, 'validation': 'pinned-build',
                      'git_blob': hashlib.sha1(b'blob %d\0' % len(self.source) + self.source).hexdigest()}
        candidate = self.base / self.path
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_bytes(self.source)
        self.git(self.base, 'add', self.path)
        self.commit(self.base, 'publication')
        self.commit_sha = self.git(self.base, 'rev-parse', 'HEAD')
        with desk.writer(self.work) as db, db:
            db.execute(lifecycle.SCHEMA)
            db.execute(lifecycle.TIMING_SCHEMA)
            db.execute('INSERT INTO lease(id,gap,receipt,expiry,closed) VALUES(?,?,?,?,?)',
                       (self.lease, self.gap, b'raw lease receipt', self.now + 100, 'submitted'))
            db.execute('''INSERT INTO lead_job(lease,cap_hash,run,base,phase,revision,reason,source,source_sha,ready,commit_sha,pr)
                        VALUES(?,?,?,?, 'submitted',1,'submitted',?,?,?,?,147274)''',
                       (self.lease, b'private cap hash', str(self.run_dir), self.pin, self.source, self.digest,
                        json.dumps(self.ready), self.commit_sha))
            db.execute('INSERT INTO lead_timing VALUES(?,1,?,?,?)', (self.lease, self.old - 3, self.old - 2, self.old - 1))
            db.execute('''INSERT INTO request(id,action,gap,lease,reason,sent,floor,received,status,body,outcome)
                        VALUES('release-ack','release',?,?,'submitted',?,?,?,200,?,'released')''',
                       (self.gap, self.lease, self.old - 1, self.old, self.old, b'raw release receipt'))
        self.destination = archive.Destination('archive-bucket', 'work/main', '743702012387', Path('/usr/bin/aws'), self.old)
        self.published = []
        self.on_publish = lambda: None
        self.proof_state = 'verified'
        self.version = 'testVersion'
        store = types.ModuleType('s3_archive_store')
        store.__dict__.update(ArchiveStoreError=StoreFault, publish=self.publish)
        self.enterContext(patch.dict(sys.modules, {'s3_archive_store': store}))
        self.enterContext(patch.object(archive, '_references'))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.cgroup = self.work / 'fixture-cgroup'
        self.cgroup.mkdir()
        (self.cgroup / 'cgroup.controllers').touch()
        self.enterContext(patch.object(checker_unit, 'CGROUP', self.cgroup))
        manager = self.enterContext(patch.object(checker_unit, '_Manager'))
        manager.return_value.show.side_effect = lambda unit, fields: dict.fromkeys(fields, '') | {
            'Id': unit, 'LoadState': 'not-found', 'ActiveState': 'inactive', 'MainPID': '0', 'ControlPID': '0'
        }

    @staticmethod
    def git(path, *args):
        return subprocess.check_output(['git', '-C', path, *args], stderr=subprocess.PIPE).decode().strip()

    def commit(self, path, message):
        self.git(path, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', message)

    def save_old(self, path, data):
        path.write_bytes(data if isinstance(data, bytes) else archive._encode(data))
        os.utime(path, (self.old, self.old))

    def attempt_fixture(self):
        cache = self.work / 'verifier-objects.git'
        self.git(self.work, 'clone', '-q', '--bare', self.base, cache)
        attempt = self.work / 'verify/lifecycle/example/1/attempt.abcdefgh'
        attempt.mkdir(parents=True, mode=0o700)
        tree = attempt / 'tree'
        tree.mkdir(mode=0o700)
        self.git(tree, 'init', '-q', '--template=', '--object-format=sha1')
        (tree / '.git/objects/info/alternates').write_text(str(cache / 'objects') + '\n')
        self.git(tree, 'update-ref', archive.UPSTREAM, self.pin)
        subprocess.run(['git', '-C', tree, 'sparse-checkout', 'set', '--no-cone', '--stdin'],
                       input=b'/*\n!/lean/PEqualNP/Outside/*\n', check=True, capture_output=True)
        self.git(tree, 'checkout', '-q', '--detach', self.pin)
        candidate = tree / self.path
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(self.source)
        (tree / 'lean/.lake/build/lib/lean').mkdir(parents=True)
        (tree / 'lean/.lake/build/lib/lean/Fixture.olean').write_bytes(b'generated fixture')
        (self.work / 'runtime/packages').mkdir(parents=True)
        (tree / 'lean/.lake/packages').symlink_to(self.work / 'runtime/packages')
        unit = f'{checker_unit.UNIT_PREFIX}{"a" * 32}.service'
        group = (f'/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/'
                 f'pnp.slice/pnp-heavy.slice/{checker_unit.SLICE}/{unit}')
        before = dict.fromkeys(checker_unit.UNIT_FIELDS, '') | {
            'Id': unit, 'LoadState': 'loaded', 'InvocationID': 'b' * 32, 'ActiveState': 'active', 'SubState': 'exited',
            'ControlGroup': group, 'MainPID': '0', 'ControlPID': '0', 'ExecMainCode': '1', 'ExecMainStatus': '0',
            'Result': 'success',
        }
        custody = {'status': 'reaped', 'outcome': 'exited', 'fault': None, 'launcher_status': 0,
                   'unit': unit, 'cgroup': group, 'attempt': attempt.name, 'boot_id': '5a83a782-2524-49b8-afb2-fffda8b586f6',
                   'source_sha256': self.digest, 'invocation': 'b' * 32, 'owner_invocation': 'c' * 32,
                   'memory_bytes': 12 * 1024**3, 'swap_bytes': 0, 'before_stop': before}
        self.save_old(attempt / 'check-unit.json', custody)
        self.save_old(attempt / 'check.log', b'accepted exact source\n')
        self.save_old(attempt / 'check-timings.json', {'staging_s': 1.0, 'sandbox_s': 3.0})
        self.save_old(attempt / 'checker-receipt.json', b'synthetic receipt still not archived')
        self.save_old(attempt.parent / 'publisher-ready.json', {'attempt': attempt.name, 'ready': self.ready})
        for directory in (tree, attempt):
            os.utime(directory, (self.old, self.old))
        return archive.Scope(self.run_dir, attempt), custody

    def publish(self, artifact, *, bucket, prefix, expected_bucket_owner, aws, evidence):
        self.assertEqual(aws, self.destination.aws)
        with tarfile.open(artifact) as bundle:
            members = {}
            for item in bundle:
                content = bundle.extractfile(item)
                assert content is not None
                with content:
                    members[item.name] = content.read()
            self.published.append(members)
        data = artifact.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        result = {'bucket': bucket, 'key': f'{prefix}/sha256/{digest}', 'sha256': digest, 'size': len(data),
                  'version_id': self.version, 'verified_at': '2026-12-03T02:40:05Z', 'evidence': str(evidence),
                  'expected_bucket_owner': expected_bucket_owner}
        archive._write_json(evidence, result | {'state': self.proof_state, 'server_side_encryption': 'AES256'})
        self.on_publish()
        return result

    def sweep(self, scope=None, *, apply=True, select=True):
        attempt = scope.attempt if scope is not None else None
        return archive.sweep(self.work, destination=self.destination if apply else None,
                             run=self.run_dir.name if select else None,
                             exact_attempt=None if attempt is None else str(attempt.relative_to(attempt.parent.parent)),
                             clock=lambda: self.now)[1]

    def test_redirected_history_does_not_starve_local_tree_reclamation(self):
        scope, _ = self.attempt_fixture()
        history = self.work / 'historical'
        history.mkdir()
        evidence = history / 'work.md'
        evidence.write_text('retained historical bytes')
        redirected = self.work / 'runs/older'
        redirected.symlink_to(history, target_is_directory=True)
        rows = archive._rows(self.work, self.now)
        earlier = {'run': str(redirected), 'received': self.old - 1}
        with patch.object(archive, '_rows', return_value=[earlier, *rows]):
            cursor, completed = archive.sweep(self.work, destination=self.destination, clock=lambda: self.now)
        self.assertTrue(completed)
        self.assertFalse(scope.tree.exists())
        self.assertTrue(redirected.is_symlink())
        self.assertEqual(evidence.read_text(), 'retained historical bytes')
        self.assertEqual(self.published[0]['frozen/candidate.lean'], self.source)
        cursor, completed = archive.sweep(self.work, destination=self.destination, after=cursor, clock=lambda: self.now)
        self.assertTrue(completed)
        self.assertIn('run/work.md', self.published[1])
        self.assertNotIn('attempt/check-unit.json', self.published[1])

    def test_watcher_reclaims_checker_beyond_older_leads_after_transient_intake_fence(self):
        scope, _ = self.attempt_fixture()
        older = []
        with desk.writer(self.work) as db, db:
            for i in range(9):
                run = self.work / f'runs/older-{i}'
                run.mkdir()
                (run / 'work.md').write_text(f'Older work {i}')
                (run / 'brief.md').write_text(f'Older assignment {i}')
                lease, gap, ack = f'older-lease-{i}', f'L-meta-{500 + i}', f'older-ack-{i}'
                received = self.old - 9 + i
                db.execute('INSERT INTO lease(id,gap,receipt,expiry,closed) VALUES(?,?,?,?,?)',
                           (lease, gap, b'raw receipt', self.now + 100, 'missing_lemma'))
                db.execute('''INSERT INTO lead_job(lease,cap_hash,run,base,phase,reason)
                    VALUES(?,?,?,?,'release','missing_lemma')''',
                           (lease, lease.encode(), str(run), self.pin))
                db.execute('''INSERT INTO request(id,action,gap,lease,reason,sent,floor,received,status,outcome)
                    VALUES(?,'release',?,?,'missing_lemma',?,?,?,200,'released')''',
                           (ack, gap, lease, received, received, received))
                older.append(archive.Scope(run).index_name)

        ticks = []

        def sleep(_seconds):
            ticks.append(len(self.published))
            if len(ticks) in (2, 3):
                with desk.writer(self.work) as db, db:
                    if len(ticks) == 2:
                        db.execute("INSERT INTO request(id,action,sent,floor) VALUES('unbound','next',?,?)",
                                   (self.now, self.now))
                    else:
                        db.execute("UPDATE request SET outcome='empty',received=? WHERE id='unbound'", (self.now,))
            if len(ticks) == 8:
                raise StopIteration

        with patch.object(archive, 'SCAN_LIMIT', 3), self.assertRaises(StopIteration):
            archive._watch(self.work, self.destination, None, None, clock=lambda: self.now, sleep=sleep)
        # Tick three is fenced, then the checker continues from its prior page.
        self.assertEqual(ticks, [1, 2, 2, 3, 4, 5, 6, 7])
        self.assertFalse(scope.tree.exists())
        self.assertIn('attempt/check-unit.json', self.published[-1])
        self.assertTrue((scope.attempt / 'check.log').is_file())
        self.assertEqual(sum((self.work / archive.STATE / name).is_file() for name in older), 6)

    def test_watcher_does_not_fall_back_after_uncertain_archive_effect(self):
        scope, _ = self.attempt_fixture()
        self.proof_state = 'unverified'

        def stop(_seconds):
            raise StopIteration

        with self.assertRaises(StopIteration):
            archive._watch(self.work, self.destination, None, None, clock=lambda: self.now, sleep=stop)
        self.assertEqual(len(self.published), 1)
        self.assertIn('attempt/check-unit.json', self.published[0])
        self.assertTrue(scope.tree.is_dir())
        self.assertFalse((self.work / archive.STATE / archive.Scope(self.run_dir).index_name).exists())

    def test_sparse_import_projection_reclaims_only_literal_pinned_paths(self):
        scope, _ = self.attempt_fixture()
        config = scope.tree / '.git/info/sparse-checkout'
        prefix = lifecycle_publish.SPARSE_OUTSIDE
        imported = b'/lean/PEqualNP/Outside/Imported.lean\n'
        self.save_old(config, prefix + b'/lean/PEqualNP/Outside/L_*.lean\n')
        self.assertFalse(self.sweep(scope))
        self.assertTrue(scope.tree.is_dir())
        subprocess.run(['git', '-C', scope.tree, 'sparse-checkout', 'set', '--no-cone', '--stdin'],
                       input=prefix + imported, check=True, capture_output=True)
        os.utime(scope.tree, (self.old, self.old))
        self.assertTrue((scope.tree / 'lean/PEqualNP/Outside/Imported.lean').is_file())
        self.assertTrue(self.sweep(scope))
        self.assertFalse(scope.tree.exists())

    def test_closed_attempt_restores_every_member_then_removes_only_tree(self):
        scope, _ = self.attempt_fixture()
        (self.run_dir / 'tree').mkdir()
        self.assertTrue(self.sweep(scope, apply=False))
        self.assertFalse((self.work / archive.STATE).exists())
        self.assertFalse((self.work / 'desk/run-prune.lock').exists())
        self.assertTrue(self.sweep(scope))
        manifest = json.loads(self.published[0].pop('manifest.json'))
        self.assertEqual(manifest['identity']['publication']['pr'], 147274)
        self.assertEqual(manifest['identity']['source_sha256'], self.digest)
        self.assertEqual(manifest['members'], {name: {'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}
                                             for name, data in self.published[0].items()})
        self.assertEqual(self.published[0]['frozen/candidate.lean'], self.source)
        self.assertEqual(set(manifest['members']), {'run/work.md', 'run/brief.md', 'frozen/candidate.lean',
                                                   'attempt/check-unit.json', 'attempt/check.log',
                                                   'attempt/check-timings.json', 'attempt/publisher-ready.json',
                                                   'ledger/readiness.json', 'ledger/timing.json'})
        self.assertFalse(scope.tree.exists())
        assert scope.attempt is not None
        self.assertTrue((scope.attempt / 'check.log').exists())
        self.assertTrue((scope.attempt / 'checker-receipt.json').exists())
        self.assertTrue((scope.attempt.parent / 'publisher-ready.json').exists())
        self.assertTrue((self.run_dir / 'work.md').exists())
        self.assertTrue((self.run_dir / 'tree').exists())
        self.assertTrue((self.run_dir / 'scratch/salvage.log').exists())
        index = json.loads((self.work / archive.STATE / scope.index_name).read_bytes())
        self.assertEqual(index['s3']['version_id'], 'testVersion')
        self.assertEqual(index['s3']['server_side_encryption'], 'AES256')
        self.assertEqual(index['s3']['expected_bucket_owner'], self.destination.expected_bucket_owner)
        self.assertTrue(Path(index['s3']['evidence']).is_file())

    def test_successful_previous_attempt_uses_its_own_frozen_candidate(self):
        scope, _ = self.attempt_fixture()
        current = b'-- different revision\n'
        digest = hashlib.sha256(current).hexdigest()
        ready = self.ready | {'git_blob': hashlib.sha1(b'blob %d\0' % len(current) + current).hexdigest()}
        self.git(self.base, 'checkout', '-q', '--detach', self.pin)
        candidate = self.base / self.path
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_bytes(current)
        self.git(self.base, 'add', self.path)
        self.commit(self.base, 'new publication')
        pin = self.git(self.base, 'rev-parse', 'HEAD')
        with desk.writer(self.work) as db, db:
            db.execute(lifecycle.SUPERSEDED_SCHEMA)
            db.execute('INSERT INTO lead_superseded_candidate VALUES (?,1,?,?,?,?)',
                       (self.lease, self.source, self.digest, digest, self.old - 4))
            db.execute('UPDATE lead_job SET revision=2,source=?,source_sha=?,ready=?,commit_sha=? WHERE lease=?',
                       (current, digest, json.dumps(ready), pin, self.lease))
            db.execute('INSERT INTO lead_timing VALUES(?,2,?,?,?)',
                       (self.lease, self.old - 3, self.old - 2, self.old - 1))
        record = scope.attempt.parent / 'publisher-ready.json'
        self.save_old(record, {'attempt': scope.attempt.name, 'ready': ready})
        self.assertFalse(self.sweep(scope))
        self.assertTrue(scope.tree.is_dir())
        self.save_old(record, {'attempt': scope.attempt.name, 'ready': self.ready})
        self.assertTrue(self.sweep(scope))
        self.assertEqual(self.published[0]['frozen/candidate.lean'], self.source)
        self.assertEqual(json.loads(self.published[0]['attempt/publisher-ready.json'])['ready'], self.ready)
        self.assertFalse(scope.tree.exists())

    def test_lead_notes_archive_without_tree_and_never_delete_lead_tree(self):
        self.assertTrue(self.sweep())
        self.assertIn('run/work.md', self.published[0])
        (self.run_dir / 'tree').mkdir()
        (self.run_dir / 'tree/unsaved.txt').write_text('keep')
        self.assertFalse(self.sweep())
        self.assertTrue((self.run_dir / 'tree/unsaved.txt').exists())
        self.assertEqual(len(self.published), 1)

    def test_missing_verified_exact_version_leaves_tree(self):
        scope, _ = self.attempt_fixture()
        self.proof_state = 'put_pending'
        self.assertFalse(self.sweep(scope))
        self.assertTrue(scope.tree.exists())
        self.proof_state, self.version = 'verified', None
        self.assertFalse(self.sweep(scope))
        state = self.work / archive.STATE
        self.assertFalse((state / scope.index_name).exists())
        self.assertTrue((state / 'faults.json').exists())
        self.assertTrue(scope.tree.exists())

    def test_post_get_ledger_recheck_observes_writes_without_read_transaction(self):
        scope, _ = self.attempt_fixture()

        def late_request():
            with desk.writer(self.work) as db, db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('''INSERT INTO request(id,action,gap,lease,sent,floor)
                            VALUES('late','beat',?,?,?,?)''', (self.gap, self.lease, self.now, self.now))

        self.on_publish = late_request
        self.assertFalse(self.sweep(scope))
        self.assertTrue(scope.tree.exists())
        self.assertTrue((self.work / archive.STATE / scope.index_name).exists())
        self.assertIn('no longer eligible', (self.work / archive.STATE / 'faults.json').read_text())

    def test_post_get_new_untracked_work_is_preserved(self):
        scope, _ = self.attempt_fixture()
        unique = scope.tree / 'lean/unique.txt'
        self.on_publish = lambda: unique.write_text('unique untracked work')
        self.assertFalse(self.sweep(scope))
        self.assertEqual(unique.read_text(), 'unique untracked work')

    def test_release_candidates_choose_newest_closed_match_before_age_and_unsettled_fences(self):
        def expect(ack, *, unassigned_take=False):
            for run in (None, self.run_dir.name):
                with self.subTest(run=run, ack=ack):
                    if run is None and unassigned_take:
                        with self.assertRaises(archive._IntakePending):
                            archive._rows(self.work, self.now)
                    else:
                        self.assertEqual([row['ack'] for row in archive._rows(self.work, self.now, run)],
                                         [] if ack is None else [ack])
            if ack is None:
                with self.assertRaisesRegex(archive.Retain, 'release ACK no longer eligible'):
                    archive._ledger(self.work, archive.Scope(self.run_dir), self.now)
            else:
                row, *_ = archive._ledger(self.work, archive.Scope(self.run_dir), self.now)
                self.assertEqual(row['ack'], ack)

        with desk.writer(self.work) as db, db:
            db.execute('''INSERT INTO request(id,action,gap,lease,reason,sent,floor,received,status,outcome)
                SELECT 'release-ack-z',action,gap,lease,reason,sent,floor,received,status,outcome
                  FROM request WHERE id='release-ack' ''')
        expect('release-ack-z')
        self.assertFalse(archive._rows(self.work, self.now, after=(self.old, str(self.run_dir))))
        self.assertEqual(archive._rows(self.work, self.now, after=(self.old, ''))[0]['ack'], 'release-ack-z')
        with desk.writer(self.work) as db, db:
            db.execute("UPDATE request SET received=? WHERE id='release-ack-z'", (self.now - 5,))
        expect(None)
        with desk.writer(self.work) as db, db:
            db.execute("UPDATE request SET outcome='gone',status=410 WHERE id='release-ack-z'")
        expect('release-ack')
        for action, gap, lease, expected in (
            ('beat', None, None, 'release-ack'),
            ('next', 'L-meta-999', None, 'release-ack'),
            ('next', None, None, None),
            ('beat', None, self.lease, None),
            ('next', self.gap, None, None),
        ):
            with self.subTest(action=action, gap=gap, lease=lease), desk.writer(self.work) as db:
                with db:
                    db.execute("DELETE FROM request WHERE id='unsettled'")
                    db.execute('''INSERT INTO request(id,action,gap,lease,sent,floor)
                        VALUES('unsettled',?,?,?,?,?)''', (action, gap, lease, self.now, self.now))
                expect(expected, unassigned_take=(action, gap, lease) == ('next', None, None))

    def test_recent_ack_or_unknown_unit_or_visible_reference_refuses(self):
        scope, custody = self.attempt_fixture()
        assert scope.attempt is not None
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE request SET received=?', (self.now - 5,))
        self.assertFalse(self.sweep(scope))
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE request SET received=?', (self.old,))
        self.save_old(scope.attempt / 'check-unit.json', custody | {'status': 'pending'})
        self.assertFalse(self.sweep(scope))
        self.save_old(scope.attempt / 'check-unit.json', custody)
        cgroup = self.cgroup / custody['cgroup'].lstrip('/')
        cgroup.mkdir(parents=True)
        self.assertFalse(self.sweep(scope))
        cgroup.rmdir()
        with patch.object(archive, '_references', side_effect=archive.Retain('visible PID holds the tree')):
            self.assertFalse(self.sweep(scope))
        self.assertFalse(self.published)
        self.assertTrue(scope.tree.exists())

    def test_unknown_proc_visibility_allows_copy_and_proof_but_never_eviction(self):
        scope, _ = self.attempt_fixture()
        with patch.object(archive, '_references', side_effect=archive.VisibilityUnknown('unreadable process')):
            self.assertTrue(self.sweep(scope, apply=False))
            self.assertFalse(self.sweep(scope))
        self.assertEqual(len(self.published), 1)
        state = self.work / archive.STATE
        self.assertTrue((state / scope.index_name).is_file())
        self.assertTrue(scope.tree.exists())
        self.assertIn('inspect host proc visibility and retry', (state / 'faults.json').read_text())

    def test_first_write_floor_prevents_upload(self):
        self.destination = archive.Destination('archive-bucket', 'work/main', '743702012387', Path('/usr/bin/aws'),
                                               self.now + 30)
        self.assertFalse(self.sweep())
        self.assertFalse(self.published)

    def test_shared_pruner_lock_defers_without_opening_ledger_or_advancing(self):
        scope, _ = self.attempt_fixture()
        cursor = (self.old - 1, str(self.work / 'runs/earlier'))
        log = io.StringIO()
        with desk._desk_lock(self.work, 'run-prune.lock', 'busy'), contextlib.redirect_stdout(log):
            with patch.object(archive, '_rows', side_effect=AssertionError('opened ledger while pruner owned lock')):
                self.assertEqual(archive.sweep(self.work, destination=self.destination, after=cursor,
                                               clock=lambda: self.now), (cursor, False))
        self.assertIn('deferred: shared run-prune.lock busy', log.getvalue())
        self.assertNotIn('prune fault', log.getvalue())
        self.assertFalse((self.work / archive.STATE).exists())
        self.assertTrue(scope.tree.is_dir())
        _, done = archive.sweep(self.work, destination=self.destination, after=cursor, clock=lambda: self.now)
        self.assertTrue(done)
        self.assertFalse(scope.tree.exists())

    def test_unsafe_desk_directory_is_not_a_busy_deferral(self):
        (self.work / 'desk').chmod(0o755)
        with self.assertRaisesRegex(desk.DeskError, 'unsafe desk directory permissions'):
            self.sweep()
        self.assertFalse(self.published)

    def test_private_or_symlinked_notes_and_unknown_lake_content_fail_closed(self):
        scope, _ = self.attempt_fixture()
        brief = self.run_dir / 'brief.md'
        brief.unlink()
        brief.symlink_to(self.run_dir / 'receipt.json')
        self.assertFalse(self.sweep(scope))
        brief.unlink()
        brief.write_text(f'private identifier {self.lease}')
        self.assertFalse(self.sweep(scope))
        brief.write_text('public statement')
        (scope.tree / 'lean/.lake/build/notes.c').write_text('not a generated module')
        self.assertFalse(self.sweep(scope))
        self.assertTrue(scope.tree.exists())
        self.assertFalse(self.published)

    def test_proc_visibility_mounts_and_fd_references_fail_closed(self):
        proc = self.work / 'fixture-proc'
        own = proc / 'self'
        own.mkdir(parents=True)
        mountinfo = own / 'mountinfo'
        visible = '1 0 0:1 / /proc rw - proc proc rw\n'
        mountinfo.write_text(visible)
        scan_references((self.run_dir,), proc=proc)
        mountinfo.write_text(visible.rstrip() + ',hidepid=2\n')
        with self.assertRaisesRegex(archive.Retain, 'proc visibility'):
            scan_references((self.run_dir,), proc=proc)
        mountinfo.write_text(visible + f'2 0 0:2 / {self.run_dir}/tree rw - tmpfs tmpfs rw\n')
        with self.assertRaisesRegex(archive.Retain, 'nested mount'):
            scan_references((self.run_dir,), proc=proc)
        mountinfo.write_text(visible)
        pid = proc / '10'
        fd = pid / 'fd'
        fd.mkdir(parents=True)
        uid = os.getuid()
        (pid / 'status').write_text(f'State:\tS (sleeping)\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n')
        (pid / 'stat').touch()
        (pid / 'cmdline').write_bytes(b'worker\0')
        for name in ('cwd', 'root', 'exe'):
            (pid / name).symlink_to('/')
        (fd / '5').symlink_to(self.run_dir / 'work.md')
        with self.assertRaisesRegex(archive.Retain, 'open file'):
            scan_references((self.run_dir,), proc=proc)
        (fd / '5').unlink()
        (pid / 'cwd').unlink()
        with self.assertRaisesRegex(archive.Retain, 'live process could not be inspected'):
            scan_references((self.run_dir,), proc=proc)

    def test_restore_rejects_escaping_members_symlink_and_wrong_hash(self):
        snapshot = archive.Snapshot({}, {'run/work.md': b'exact\n'}, None, ())
        for n, (name, kind, data) in enumerate((('../outside', tarfile.REGTYPE, b'oops'),
                                                ('run/work.md', tarfile.SYMTYPE, b''),
                                                ('run/work.md', tarfile.REGTYPE, b'bad'))):
            tar = self.work / f'bad-{n}.tar'
            with tarfile.open(tar, 'w') as bundle:
                member = tarfile.TarInfo(name)
                member.type, member.linkname, member.size = kind, '../outside', len(data)
                bundle.addfile(member, io.BytesIO(data))
            with self.assertRaises(archive.Retain):
                archive._restore(tar, self.work / f'restore-{n}', snapshot)
        self.assertFalse((self.work / 'outside').exists())


if __name__ == '__main__':
    unittest.main()
