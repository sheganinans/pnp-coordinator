from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from research_signal import artifact, canonical, eligible, matches_grant, ready


COMMAND = 'pnp-research-receive-v1'
SCRIPT = Path(__file__).resolve().with_name('research_signal.py')
SOURCE = b'-- Synthetic transport fixture only; not a proof.\n'
STATEMENT = 'Synthetic transport fixture  (not a posted statement): α\n'


class ResearchSignal(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.receipts = self.root / 'research-receipts'
        self.receipts.mkdir(mode=0o700)
        self.manifest = self.root / 'manifest.json'
        unit = 'L-fixture9-composite-0'
        module = 'PEqualNP.Outside.L_fixture9_composite_0'
        path = 'lean/PEqualNP/Outside/L_fixture9_composite_0.lean'
        artifact = f'entries/{unit}/{path}'
        digest = sha256(SOURCE).hexdigest()
        self.entry = dict(status='ready', target_unit=unit, value=None, artifact=artifact, path=path,
                          module=module, sha256=digest, statement_sha256=sha256(STATEMENT.encode()).hexdigest(),
                          verdict=f'ACCEPTED (check): {module}; axioms SYNTHETIC-CLAIM-NOT-A-VERDICT',
                          source=dict(unit=unit, generation='000001', kind='exact_proof', path=path,
                                      pin='a' * 40, sha256=digest),
                          target=dict(id=unit, kind='prove', checker_kind='check', statement=STATEMENT,
                                      file=path, module=module, imports=['Mathlib', 'PEqualNP.Defs'],
                                      posted_at='2026-12-02T00:00:00Z'))
        self.export = dict(schema='pnp-dry-submission-v1', dry_run=True, submitted=False, board_error=None,
                           local_pin='b' * 40, upstream_pin='b' * 40, candidates=[self.entry])
        self.artifact = self.root / artifact
        self.artifact.parent.mkdir(parents=True)
        self.artifact.write_bytes(SOURCE)

    def run_cli(self, *args, data=b'', command=COMMAND, stdout=subprocess.PIPE):
        env = os.environ.copy()
        env.pop('SSH_ORIGINAL_COMMAND', None)
        if command is not None:
            env['SSH_ORIGINAL_COMMAND'] = command
        return subprocess.run([sys.executable, '-I', str(SCRIPT), *map(str, args)], input=data,
                              stdout=stdout, stderr=subprocess.PIPE, timeout=5, env=env)

    def pack(self, *, ok=True):
        self.manifest.write_text(json.dumps(self.export))
        res = self.run_cli('pack', self.manifest, 0)
        self.assertEqual(res.returncode, 0 if ok else 2, res.stderr)
        return res.stdout

    def receive(self, data, *, capacity=2**20, **kwargs):
        return self.run_cli('receive', self.receipts, '--capacity-bytes', capacity, data=data, **kwargs)

    def test_lost_ack_and_restart_leave_one_frozen_artifact_and_identical_receipt(self):
        transport = self.pack()
        first = self.receive(transport, stdout=subprocess.DEVNULL)
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.receive(transport)
        third = self.receive(self.pack(), capacity=1)  # duplicates do not use quota
        self.assertEqual((second.returncode, third.returncode), (0, 0), (second.stderr, third.stderr))
        self.assertEqual(second.stdout, third.stdout)
        receipt = json.loads(second.stdout)
        self.assertEqual(receipt, {'state': 'received', 'id': receipt['id'], 'source_sha256': sha256(SOURCE).hexdigest()})
        header, _, source = transport.partition(b'\n')
        with sqlite3.connect(self.receipts / 'received.sqlite3') as db:
            self.assertEqual(db.execute('SELECT id,header,source FROM received').fetchall(),
                             [(receipt['id'], header, source)])
        self.assertEqual(source, SOURCE)

    def test_changed_bytes_conflict_even_when_digest_and_length_are_self_consistent(self):
        transport = self.pack()
        original = self.receive(transport)
        self.assertEqual(original.returncode, 0, original.stderr)
        raw, _, data = transport.partition(b'\n')
        row = json.loads(raw)
        changed = data + b'-- changed under the same identity\n'
        row.update(source_sha256=sha256(changed).hexdigest(), bytes=len(changed))
        result = self.receive(json.dumps(row).encode() + b'\n' + changed)
        self.assertEqual((result.returncode, result.stdout), (2, b''))
        self.assertIn(b'immutable signal identity conflict', result.stderr)
        self.assertEqual(self.receive(transport).stdout, original.stdout)

    def test_bad_digest_oversize_extra_bytes_and_other_command_leave_no_receipt(self):
        transport = self.pack()
        header = json.loads(transport.partition(b'\n')[0])
        for data, args in ((transport[:-2] + b'?\n', {}), (transport + b'\n', {}),
                           (b' ' * (64 * 1024 + 1) + transport, {}),
                           (transport, {'command': None}), (transport, {'command': COMMAND + ' '}),
                           (transport, {'command': 'not-the-receiver'}), (transport, {'capacity': 1})):
            with self.subTest(args=args, size=len(data)):
                result = self.receive(data, **args)
                self.assertEqual((result.returncode, result.stdout), (2, b''), result.stderr)
                self.assertIsNone(artifact(self.root, header['id']))
        self.assertEqual(self.receive(transport).returncode, 0)

    def test_pack_does_not_send_stale_mutated_or_nonordinary_inputs(self):
        target = self.entry['target']
        for field, key, bad_value in ((self.export, 'upstream_pin', 'c' * 40),
                                      (target, 'statement', 'changed'), (target, 'kind', 'refute'),
                                      (target, 'shard_spec', '0..1'), (self.entry, 'status', 'duplicate')):
            saved = field.get(key)
            field[key] = bad_value
            with self.subTest(key=key):
                self.assertEqual(self.pack(ok=False), b'')
            field[key] = saved
        self.artifact.write_bytes(SOURCE + b'changed')
        self.assertEqual(self.pack(ok=False), b'')

    def test_invalid_kind_and_malformed_identity_cannot_persist(self):
        header, _, source = self.pack().partition(b'\n')
        for changes in ({'kind': 'refute'}, {'proof_pin': 'HEAD'}, {'source_pin': 'a' * 39},
                        {'path': '../elsewhere'}, {'imports': 'Mathlib'}, {'bytes': True},
                        {'authentic': True}, {'id': '0' * 64}):
            with self.subTest(changes=changes):
                row = json.loads(header) | changes
                self.assertEqual(self.receive(canonical(row) + b'\n' + source).returncode, 2)
        self.assertEqual(self.receive(b'{"id":"a",' + header[1:] + b'\n' + source).returncode, 2)
        self.assertFalse((self.receipts / 'received.sqlite3').exists())

    def test_nonprivate_directory_and_redirected_ledger_are_refused(self):
        transport = self.pack()
        self.receipts.chmod(0o755)
        self.assertEqual(self.receive(transport).returncode, 2)
        self.assertFalse((self.receipts / 'received.sqlite3').exists())
        self.receipts.chmod(0o700)
        target = self.root / 'elsewhere'
        (self.receipts / 'received.sqlite3').symlink_to(target)
        self.assertEqual(self.receive(transport).returncode, 2)
        self.assertFalse(target.exists())

    def test_artifact_checks_canonical_storage_identity_and_exact_source(self):
        transport = self.pack()
        row = json.loads(transport.partition(b'\n')[0])
        self.assertEqual(self.receive(transport).returncode, 0)
        self.assertEqual(artifact(self.root, row['id']), (row, SOURCE))
        self.assertIsNone(artifact(self.root, '0' * 64))
        with sqlite3.connect(self.receipts / 'received.sqlite3') as db:
            for header, source in ((canonical(row) + b' ', SOURCE), (canonical(row), b'?' + SOURCE[1:]),
                                   (canonical(row | {'proof_pin': 'c' * 40}), SOURCE)):
                with self.subTest(header=header, source=source):
                    db.execute('UPDATE received SET header=?, source=?', (header, source))
                    db.commit()
                    self.assertIsNone(artifact(self.root, row['id']))

    def test_ready_requires_local_accepted_ancestry_and_unlanded_target(self):
        proofs = self.root / 'proofs'
        proofs.mkdir()

        def git(*args):
            result = subprocess.run(['git', '-C', proofs, '-c', 'user.name=Fixture',
                                     '-c', 'user.email=fixture@example.invalid', *args],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.decode().strip()

        git('init', '--quiet')
        git('commit', '--allow-empty', '-m', 'initial accepted fixture')
        pinned = git('rev-parse', 'HEAD')
        git('commit', '--allow-empty', '-m', 'advance accepted fixture')
        accepted = git('rev-parse', 'HEAD')
        git('update-ref', 'refs/remotes/upstream/main', accepted)
        git('checkout', '--detach', pinned)
        git('commit', '--allow-empty', '-m', 'unaccepted sibling fixture')
        for pin in ('b' * 40, git('rev-parse', 'HEAD'), pinned):
            self.export.update(local_pin=pin, upstream_pin=pin)
            transport = self.pack()
            self.assertEqual(self.receive(transport).returncode, 0)
            row = json.loads(transport.partition(b'\n')[0])
            if pin != pinned:
                self.assertIsNone(ready(self.root, row['id'], excluded=set()))
        self.assertEqual(ready(self.root, row['id'], excluded=set()), (row, SOURCE))
        for excluded in (row['id'], row['unit'], row['unit'].replace('-', '_')):
            self.assertIsNone(ready(self.root, row['id'], excluded={excluded}))
        git('checkout', '--detach', accepted)
        dest = proofs / self.entry['path']
        dest.parent.mkdir(parents=True)
        dest.write_bytes(SOURCE)
        git('add', '--', self.entry['path'])
        git('commit', '-m', 'land unrelated fixture')
        git('update-ref', 'refs/remotes/upstream/main', 'HEAD')
        self.assertIsNone(ready(self.root, row['id'], excluded=set()))
        self.assertEqual(artifact(self.root, row['id']), (row, SOURCE))
        landed = git('rev-parse', 'HEAD')
        self.export.update(local_pin=landed, upstream_pin=landed)
        packet = self.pack()
        self.assertEqual(self.receive(packet).returncode, 0)
        landed_row = json.loads(packet.partition(b'\n')[0])
        git('rm', '--', self.entry['path'])
        git('commit', '-m', 'delete unrelated fixture')
        git('update-ref', 'refs/remotes/upstream/main', 'HEAD')
        self.assertFalse(eligible(self.root, landed_row))
        self.assertIsNone(ready(self.root, landed_row['id'], excluded={row['id']}))

    def test_grant_matches_exact_posting_and_ordered_imports(self):
        row = json.loads(self.pack().partition(b'\n')[0])
        gap = self.entry['target']
        self.assertTrue(matches_grant(row, {'gap': gap}))
        for changes in ({'kind': 'refute'}, {'id': gap['id'].replace('-', '_')},
                        {'posted_at': gap['posted_at'].replace('Z', '+00:00')},
                        {'imports': gap['imports'][::-1]}, {'statement': STATEMENT.strip()},
                        {'file': 'elsewhere'}, {'module': 'Elsewhere'}, {'shard_spec': ''}):
            with self.subTest(changes=changes):
                self.assertFalse(matches_grant(row, {'gap': gap | changes}))
        self.assertFalse(matches_grant(row, {'gap': gap, 'shard': 0}))
        self.assertFalse(matches_grant(row, {'gap': gap, 'lease': {'terms': {'search_assignment': {}}}}))


if __name__ == '__main__':
    unittest.main()
