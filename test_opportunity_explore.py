from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest

import desk
import frontier
import lifecycle
import opportunity_explore as explore


GAP = 'L-meta-1234'
SESSION = 'a191e216-14d6-470e-b3df-bf3572cf2215'
NEXT_SESSION = 'main-restarted'
CAPSULE = 'Public reduction question: ∃ x, P x\n\tCompare the induction hypotheses.'
REPORT = {'disposition': 'promising', 'finding': 'The induction parameter may transfer.',
          'first_check': 'Compare the quantified bounds.', 'limits': 'No proof or lease established.'}


class ExplorationJournal(unittest.TestCase):
    def setUp(self):
        scratch = frontier.WORK / 'verify' / 'opportunity-exploration' / 'journal'
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        fixture = TemporaryDirectory(prefix='journal-test.', dir=scratch)
        self.addCleanup(fixture.cleanup)
        self.work = Path(fixture.name)
        self.root = self.work / 'frontier'

    def enqueue(self, evidence, capsule=CAPSULE, *, gap=GAP):
        key = sha256(f'{gap}\0{evidence}'.encode()).hexdigest()
        return explore.enqueue(self.root, gap=gap, key=key, capsule=capsule)

    def cli(self, *args, stdin=b'', code=0) -> dict:
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = explore.main([str(arg) for arg in args], work=self.work, stdin=BytesIO(stdin))
        self.assertEqual(result, code, err.getvalue())
        if code:
            self.assertEqual(out.getvalue(), '')
            return {'stderr': err.getvalue()}
        self.assertEqual(err.getvalue(), '')
        return json.loads(out.getvalue())

    def test_atomic_queue_capacity_dedup_and_fifo(self):
        self.assertTrue(self.enqueue('oldest'))
        with ThreadPoolExecutor(max_workers=8) as workers:
            results = list(workers.map(lambda _: self.enqueue('raced key', gap='L-meta-3000'), range(8)))
            self.assertEqual(sum(results), 1)
            results = list(workers.map(lambda n: self.enqueue(n, gap=f'L-meta-{n + 4000}'), range(26)))
            self.assertEqual(sum(results), 14)
        self.assertEqual(explore.inbox(self.root)['queued'], 16)
        self.assertFalse(self.enqueue('overflow'))
        self.assertEqual(explore.claim(self.root, SESSION), {'state': 'invoking', 'id': 1, 'capsule': CAPSULE})
        self.assertTrue(self.enqueue('overflow'))  # Claimed rows do not occupy the backlog.
        self.assertEqual(explore.claim(self.root, SESSION)['id'], 2)
        self.assertEqual(explore.inbox(self.root)['queued'], 15)
        self.assertEqual(explore.claim(self.root, NEXT_SESSION), {'state': 'idle'})

    def test_global_reservations_survive_new_owners_until_exact_terminal_evidence(self):
        for index in range(8):
            self.assertTrue(self.enqueue(index, gap=f'L-meta-{index + 2000}'))
        with ThreadPoolExecutor(max_workers=8) as workers:
            owners = [f'main-{index}' for index in range(8)]
            results = list(workers.map(lambda owner: explore.claim(self.root, owner), owners))
        active = sorted((result['id'], owner) for owner, result in zip(owners, results)
                        if result['state'] == 'invoking')
        self.assertEqual([ident for ident, _ in active], [1, 2])
        (first, first_owner), (second, second_owner) = active
        self.cli('record', first_owner, first, 'job-1', 'Researcher1')
        self.assertEqual(explore.claim(self.root, NEXT_SESSION), {'state': 'idle'})
        reason = 'Confirmed the previous invocation cannot start.'
        self.cli('resolve', NEXT_SESSION, second, reason, code=2)
        self.assertEqual(explore.claim(self.root, NEXT_SESSION), {'state': 'idle'})
        self.assertEqual(self.cli('resolve', second_owner, second, reason), {'state': 'resolved'})
        self.assertEqual(self.cli('resolve', second_owner, second, reason), {'state': 'resolved'})
        self.cli('resolve', second_owner, second, 'Different reason', code=2)
        self.cli('record', second_owner, second, 'job-late', 'Researcher2', code=2)
        self.assertEqual(explore.claim(self.root, NEXT_SESSION)['id'], 3)
        self.cli('resolve', first_owner, first, 'Confirmed the recorded job is dead.')
        self.cli('settle', first_owner, first, 'job-1', 'completed', code=2)
        self.assertEqual(explore.claim(self.root, NEXT_SESSION)['id'], 4)
        self.assertFalse(self.enqueue(0, gap='L-meta-2000'))
        self.assertFalse(self.enqueue(1, gap='L-meta-2001'))

    def test_exact_receipts_and_settlement_are_idempotent_and_immutable(self):
        self.assertTrue(self.enqueue('one'))
        self.assertTrue(self.enqueue('two', gap='L-meta-1235'))
        ident = explore.claim(self.root, SESSION)['id']
        other = explore.claim(self.root, SESSION)['id']
        self.cli('settle', SESSION, ident, 'job-1', 'completed', code=2)
        self.cli('record', NEXT_SESSION, ident, 'job-1', 'Researcher1', code=2)
        recorded = self.cli('record', SESSION, ident, 'job-1', 'Researcher1')
        self.assertEqual(recorded, {'state': 'running', 'job': 'job-1', 'agent': 'Researcher1'})
        self.cli('record', SESSION, ident, 'job-1', 'Researcher2', code=2)
        self.cli('record', SESSION, other, 'job-1', 'Researcher1', code=2)
        self.cli('settle', NEXT_SESSION, ident, 'job-1', 'completed', code=2)
        self.cli('settle', SESSION, ident, 'job-else', 'completed', code=2)
        payload = json.dumps(REPORT).encode()
        self.assertEqual(self.cli('settle', SESSION, ident, 'job-1', 'completed', stdin=payload),
                         {'state': 'completed'})
        before = self.cli('inbox')
        self.assertEqual(self.cli('record', SESSION, ident, 'job-1', 'Researcher1'), recorded)
        # JSON field order and whitespace are not part of the structured receipt.
        self.cli('settle', SESSION, ident, 'job-1', 'completed', stdin=json.dumps(REPORT, sort_keys=True).encode())
        self.cli('settle', SESSION, ident, 'job-1', 'completed', code=2)
        self.cli('settle', SESSION, ident, 'job-1', 'failed', stdin=payload, code=2)
        self.cli('resolve', SESSION, ident, 'Already completed.', code=2)
        self.assertFalse(self.enqueue('one', 'Altered capsule for same mathematical evidence.'))
        self.assertEqual(self.cli('inbox'), before)
        self.assertEqual(before['active_ids'], [other])
        item = before['items'][1]
        self.assertEqual((item['phase'], item['session'], item['job'], item['agent']),
                         ('completed', SESSION, 'job-1', 'Researcher1'))
        self.assertEqual((item['capsule'], item['report']), (CAPSULE, REPORT))
        self.assertEqual(item['gap'], GAP)
        for stamp in ('queued_at', 'claimed_at', 'recorded_at', 'settled_at'):
            self.assertIsInstance(item[stamp], float)
        first_page = self.cli('inbox', '--limit', 1)
        self.assertEqual(first_page['next_before'], other)
        self.assertEqual(self.cli('inbox', '--before', other)['items'], [item])
        self.assertFalse((self.work / 'desk').exists())

    def test_reject_unsafe_capsules_reports_and_operator_reason_without_echo(self):
        unsafe = ('\0', '\r', '\u0085', '\u202e', '\ufff9', '\ud800', SESSION, 'ghp_' + 'x' * 36,
                  'Authorization: Bearer abcdef0123456789', 'token="private-value"',
                  'https://user:pass@example.invalid/', 'R' * 43, '-----BEGIN OPENSSH PRIVATE KEY-----')
        for text in unsafe:
            with self.subTest(text=repr(text)), self.assertRaises(ValueError):
                self.enqueue('invalid capsule', f'Public math\n{text}')
        for gap, key in (('not-a-gap', 'a' * 64), (GAP, 'A' * 64), (GAP, 'a' * 63), (GAP, 1)):
            with self.assertRaises(ValueError):
                explore.enqueue(self.root, gap=gap, key=key, capsule=CAPSULE)
        with self.assertRaises(ValueError):
            self.enqueue('blank', '\t\n')
        with self.assertRaises(ValueError):
            self.enqueue('unicode size', '∃' * 2731)
        self.assertFalse(self.root.exists())
        exact_bound = '∃' * 2730 + 'π'
        self.assertEqual(len(exact_bound.encode()), 8192)
        self.assertTrue(self.enqueue('valid size', exact_bound))
        with self.assertRaises(ValueError):
            explore.claim(self.root, 'bad owner/')
        ident = explore.claim(self.root, SESSION)['id']
        self.cli('record', SESSION, ident, 'job-1', 'Researcher1')
        self.cli('resolve', SESSION, ident, f'password=private-value {SESSION}', code=2)
        bad_reports = [b'{', b'\xff', b' ' * 13000, b'{"disposition":"no-route","disposition":"promising"}',
                       *[json.dumps({**REPORT, 'limits': value}).encode()
                         for value in (*unsafe, '', '∃' * 342, 12)],
                       json.dumps({**REPORT, 'action': 'nominate'}).encode(),
                       json.dumps({**REPORT, 'disposition': 'unknown'}).encode()]
        for bad in bad_reports:
            with self.subTest(payload=bad[:50]):
                error = self.cli('settle', SESSION, ident, 'job-1', 'completed', stdin=bad, code=3)['stderr']
                self.assertNotIn('private-value', error)
                self.assertNotIn(SESSION, error)
        self.assertEqual(self.cli('inbox')['items'][0]['phase'], 'running')
        blank = {'disposition': 'needs-evidence', 'finding': '', 'first_check': '', 'limits': ''}
        self.cli('settle', SESSION, ident, 'job-1', 'failed', stdin=json.dumps(blank).encode())
        self.assertEqual(self.cli('inbox')['items'][0]['report'], blank)
        self.assertTrue(self.enqueue('known terminal without report'))
        second = explore.claim(self.root, SESSION)['id']
        self.cli('record', SESSION, second, 'job-2', 'Researcher2')
        self.cli('settle', SESSION, second, 'job-2', 'completed', stdin=bad_reports[0], code=3)
        self.cli('settle', SESSION, second, 'job-2', 'completed')
        self.cli('settle', SESSION, second, 'job-2', 'completed', stdin=b'null')
        self.assertIsNone(self.cli('inbox')['items'][0]['report'])

    def test_cli_fences_read_only_but_do_not_require_armed_desk_or_free_lease(self):
        idle = {'state': 'idle'}
        self.assertEqual(self.cli('claim', SESSION), idle)
        self.assertEqual(self.cli('inbox')['items'], [])
        self.assertFalse(self.root.exists())
        with frontier.journal(self.root, write=True):
            pass
        self.assertEqual(self.cli('claim', SESSION), idle)
        capsule = json.dumps({'target_binding': {'mode': 'check', 'statement_sha256': 'b' * 64}})
        self.assertTrue(self.enqueue('first candidate', capsule))
        self.assertTrue(self.enqueue('next candidate', capsule, gap='L-meta-1235'))
        self.assertEqual(self.cli('claim', SESSION), idle)  # Standby.
        authority = self.work / 'authority.json'
        authority.write_text(json.dumps({'handle': desk.HANDLE, 'retired': [], 'not_before': 0,
                                         'handoff': 'isolated fixture'}))
        authority.chmod(0o600)
        self.assertEqual(self.cli('claim', SESSION), idle)  # No trusted local accepted ref.
        checkout = self.work / 'proofs'
        checkout.mkdir()
        env = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}

        def git(*args):
            return subprocess.check_output(['git', '-C', str(checkout), *args], env=env, text=True, timeout=4).strip()

        def commit(message):
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit',
                '-qm', message, '--allow-empty')
            return git('rev-parse', 'HEAD')

        git('init', '-q', '--template=', '--object-format=sha1')
        clear = commit('clear')
        (checkout / 'STOP').touch()
        git('add', 'STOP')
        stopped = commit('stopped')
        git('update-ref', 'refs/remotes/upstream/main', stopped)
        self.assertEqual(self.cli('claim', SESSION), idle)
        self.assertFalse((self.work / 'desk').exists())

        directory = desk._desk_directory(self.work)
        with desk._journal(directory, create=True) as db, db:
            db.execute('INSERT INTO upstream_stop VALUES (1,?)', (stopped,))
            db.executemany('INSERT INTO lease(id,gap,receipt,expiry) VALUES (?,?,?,?)',
                           [(f'fixture-{i}', f'L-meta-{i}', b'private fixture', 4e9) for i in range(desk.CAPACITY)])
            db.execute("INSERT INTO request(id,action,sent,floor) VALUES ('private-request','next',0,0)")
        git('update-ref', 'refs/remotes/upstream/main', clear)
        self.assertEqual(self.cli('claim', SESSION), idle)  # Removed marker still latched.
        with desk._journal(directory) as db, db:
            db.execute('DELETE FROM upstream_stop')  # Simulate operator reconciliation in the isolated fixture.
        ledger = directory / 'state.sqlite3'
        before = ledger.read_bytes()
        result = self.cli('claim', SESSION)
        self.assertEqual(result, {'state': 'invoking', 'id': 1, 'capsule': capsule})
        self.assertEqual(ledger.read_bytes(), before)
        with closing(sqlite3.connect(ledger)) as db:
            self.assertEqual(db.execute('SELECT armed FROM intake').fetchone()[0], 0)
        git('update-ref', 'refs/remotes/upstream/main', stopped)
        self.assertEqual(self.cli('claim', SESSION), idle)
        self.cli('record', SESSION, 1, 'job-1', 'Researcher1')
        self.cli('settle', SESSION, 1, 'job-1', 'cancelled')
        self.assertEqual(self.cli('inbox')['queued'], 1)
        git('update-ref', 'refs/remotes/upstream/main', clear)
        git('reset', '--hard', clear)
        path = frontier.proof_path('L-meta-1235')
        (checkout / path).parent.mkdir(parents=True)
        (checkout / path).write_text('theorem witness : True := True.intro\n')
        git('add', path)
        git('update-ref', 'refs/remotes/upstream/main', commit('accepted target'))
        self.assertEqual(self.cli('claim', SESSION), idle)
        latest = self.cli('inbox')['items'][0]
        self.assertEqual((latest['phase'], latest['reason']), ('withdrawn', 'accepted-proof'))
        self.assertIsNone(latest['job'])

        self.assertTrue(self.enqueue('privately checked', capsule, gap='L-meta-1236'))
        with desk._journal(directory) as db, db:
            db.executescript(lifecycle.SCHEMA)
            db.execute("INSERT INTO lease(id,gap,receipt,expiry) VALUES ('checked-lease',?,X'00',4e9)",
                       ('L-meta-1236',))
            db.execute("INSERT INTO lead_job(lease,cap_hash,run,base,phase,ready) VALUES "
                       "('checked-lease',X'00','fixture',?,'ready',?)", (clear, json.dumps({
                           'gap': 'L-meta-1236', 'mode': 'check', 'statement_sha256': 'b' * 64})))
        self.assertEqual(self.cli('claim', SESSION), idle)
        local = self.cli('inbox')['items'][0]
        self.assertEqual((local['phase'], local['reason']), ('withdrawn', 'locally-checked'))


if __name__ == '__main__':
    unittest.main()
