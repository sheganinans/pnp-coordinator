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
from unittest.mock import patch

import desk
import desk_opportunities
import frontier
import lifecycle
import opportunity_explore as explore


GAP = 'L-meta-1234'
SESSION = 'a191e216-14d6-470e-b3df-bf3572cf2215'
NEXT_SESSION = 'main-restarted'
CAPSULE = 'Public reduction question: ∃ x, P x\n\tCompare the induction hypotheses.'
REPORT = {'disposition': 'promising', 'finding': 'The induction parameter may transfer.',
          'first_check': 'Compare the quantified bounds.', 'limits': 'No proof or lease established.'}
PREMISE = {'finding': 'For finite α, a strict subset has smaller cardinality.',
           'first_check': 'Try the statement for Fin 2.', 'limits': 'Finite types with decidable equality.'}
PREMISE_CAPSULE = json.dumps(PREMISE, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def scout_with_helper(report, helper):
    return {**report, **{field: f'{report[field]}\n--- standalone helper ---\n{text}'
                         for field, text in helper.items()}}
# Exact schema and enqueue SQL from the still-running pre-execution watcher.
_OLD_SCHEMA = '''
CREATE TABLE IF NOT EXISTS opportunity_explore (
    id INTEGER PRIMARY KEY, gap TEXT NOT NULL, key TEXT NOT NULL UNIQUE,
    capsule TEXT NOT NULL, queued_at REAL NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('queued','invoking','running','completed','failed','cancelled','resolved','withdrawn')),
    session TEXT, claimed_at REAL, job TEXT, agent TEXT, recorded_at REAL,
    settled_at REAL, report TEXT, reason TEXT,
    UNIQUE(session,job),
    CHECK((session IS NULL) = (phase IN ('queued','withdrawn'))),
    CHECK((session IS NULL) = (claimed_at IS NULL)),
    CHECK((job IS NULL) = (agent IS NULL)),
    CHECK((job IS NULL) = (recorded_at IS NULL)),
    CHECK(phase='resolved' OR (job IS NULL) = (phase IN ('queued','invoking','withdrawn'))),
    CHECK((settled_at IS NOT NULL) = (phase IN ('completed','failed','cancelled','resolved','withdrawn'))),
    CHECK(report IS NULL OR phase IN ('completed','failed','cancelled')),
    CHECK((reason IS NOT NULL) = (phase IN ('resolved','withdrawn'))));
CREATE INDEX IF NOT EXISTS opportunity_explore_open ON opportunity_explore(phase,id)
 WHERE phase IN ('queued','invoking','running');
'''


class ExplorationJournal(unittest.TestCase):
    def setUp(self):
        scratch = frontier.WORK / 'verify' / 'opportunity-execution' / 'ledger'
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        fixture = TemporaryDirectory(prefix='journal-test.', dir=scratch)
        self.addCleanup(fixture.cleanup)
        self.work = Path(fixture.name)
        self.root = self.work / 'frontier'

    def enqueue(self, evidence, capsule=CAPSULE, *, gap=GAP):
        key = sha256(f'{gap}\0{evidence}'.encode()).hexdigest()
        return explore.enqueue(self.root, gap=gap, key=key, capsule=capsule)

    def held(self, name, *, revision=0, premise=PREMISE, now=None):
        return explore.enqueue_held(self.work, gap=GAP, run=self.run_path(name), revision=revision,
                                    premise=premise, now=now)

    def run_path(self, name):
        return self.work.resolve() / 'runs' / name

    def status(self, name, revision=0):
        return explore.held_status(self.work, run=self.run_path(name), revision=revision)

    def scout_report(self, evidence, *, report=REPORT, capsule=CAPSULE, outcome='completed'):
        self.assertTrue(self.enqueue(evidence, capsule))
        ident = explore.claim(self.root, SESSION)['id']
        job = f'scout-job-{ident}'
        self.cli('record', SESSION, ident, job, 'Scout')
        self.assertEqual(self.cli('settle', SESSION, ident, job, outcome, stdin=json.dumps(report).encode()),
                         {'state': outcome})
        return ident

    def clear_fences(self, current=None, *, blobs=None):
        accepted = desk.upstream.Accepted('a' * 40, False)
        accepted_patch = patch.object(explore, '_accepted_for_claim', return_value=accepted)
        blob_patch = patch.object(desk.upstream, 'pinned_proof_blobs', return_value=blobs or {})
        route_patch = patch.object(lifecycle, 'helper_route_is_current', side_effect=current,
                                   return_value=True)
        for change in (accepted_patch, blob_patch, route_patch):
            change.start()
            self.addCleanup(change.stop)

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
        item = next(row for row in before['items'] if row['id'] == ident)
        self.assertEqual((item['phase'], item['session'], item['job'], item['agent']),
                         ('completed', SESSION, 'job-1', 'Researcher1'))
        self.assertEqual((item['capsule'], item['report']), (CAPSULE, REPORT))
        self.assertEqual(item['gap'], GAP)
        for stamp in ('queued_at', 'claimed_at', 'recorded_at', 'settled_at'):
            self.assertIsInstance(item[stamp], float)
        first_page = self.cli('inbox', '--limit', 1)
        newest, *older = before['items']
        self.assertEqual((newest['lane'], newest['parent_id']), ('execute', ident))
        self.assertEqual(first_page['next_before'], newest['id'])
        self.assertEqual(self.cli('inbox', '--before', newest['id'])['items'], older)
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

    def test_live_old_watcher_excludes_executor_backlog_during_migration(self):
        with frontier.journal(self.root, write=True) as db:
            db.executescript(_OLD_SCHEMA)

        def old_enqueue(n):
            gap = f'L-meta-{n + 6000}'
            key = sha256(f'old exact evidence {n}'.encode()).hexdigest()
            with frontier.journal(self.root, write=True) as db:
                db.execute('BEGIN IMMEDIATE')
                return db.execute('''
                    INSERT INTO opportunity_explore(gap,key,capsule,queued_at,phase)
                    SELECT ?,?,?,?,'queued'
                     WHERE (SELECT count(*) FROM opportunity_explore WHERE phase='queued') < ?
                    ON CONFLICT(key) DO NOTHING
                ''', (gap, key, CAPSULE, float(n), 16)).rowcount

        self.assertEqual(old_enqueue(0), 1)
        self.assertEqual(self.status('unissued'), {'state': 'idle'})
        self.assertEqual(self.cli('inbox')['lanes']['execute']['queued'], 0)
        with ThreadPoolExecutor(max_workers=6) as workers:
            writes = [(workers.submit(self.held, f'run-{n}'), workers.submit(old_enqueue, n))
                      for n in range(1, 18)]
            self.assertEqual(sum(watcher.result() for _, watcher in writes), 15)
            self.assertEqual(len({held.result()['id'] for held, _ in writes}), 17)
        lanes = self.cli('inbox')['lanes']
        self.assertEqual((lanes['scout']['queued'], lanes['execute']['queued']), (16, 17))
        self.assertEqual(explore.claim(self.root, SESSION), {'state': 'invoking', 'id': 1, 'capsule': CAPSULE})
        self.assertTrue(self.enqueue('new producer after migration'))
        self.assertEqual(old_enqueue(90), 0)

    def test_completed_promising_scout_hands_off_only_three_standalone_fields_once(self):
        self.clear_fences()
        scout = json.dumps({'public_proposition': 'theorem specialGoal : F 4 = 9',
                            'accepted_shapes': [{'path': 'lean/Special.lean'}],
                            'target_binding': {'statement_sha256': 'a' * 64}, 'gap': GAP})
        report = scout_with_helper({**REPORT, 'finding': 'The accepted header lean/Special.lean uses induction.'}, PREMISE)
        parent = self.scout_report('promising', report=report, capsule=scout)
        replay = json.dumps(report, indent=2).encode()
        self.assertEqual(self.cli('settle', SESSION, parent, f'scout-job-{parent}', 'completed', stdin=replay),
                         {'state': 'completed'})
        self.assertEqual(self.cli('inbox')['lanes']['execute']['queued'], 1)
        job = self.cli('claim', SESSION, '--lane', 'execute')
        ident = job['id']
        self.assertNotEqual(parent, ident)
        self.assertEqual(job, {'state': 'invoking', 'id': ident,
                               'capsule': PREMISE_CAPSULE})
        self.cli('record', SESSION, ident, f'scout-job-{parent}', 'Executor', code=2)
        self.cli('record', SESSION, ident, 'execute-job', 'Executor')
        helper_result = {'disposition': 'promising', **PREMISE}
        self.assertEqual(self.cli('settle', SESSION, ident, 'execute-job', 'completed',
                                  stdin=json.dumps(helper_result).encode()),
                         {'state': 'completed'})
        self.assertEqual(self.cli('claim', SESSION, '--lane', 'execute'), {'state': 'idle'})
        receipt = next(item for item in self.cli('inbox')['items'] if item['id'] == ident)
        self.assertEqual((receipt['lane'], receipt['parent_id'], receipt['origin'], receipt['outcome']),
                         ('execute', parent, 'scout-report', 'completed'))
        self.assertEqual(receipt['report'], helper_result)
        scout_record = next(item for item in self.cli('inbox')['items'] if item['id'] == parent)
        self.assertEqual(scout_record['report'], report)
        self.assertEqual(scout_record['helper_route'], {'decision': 'queued', 'id': ident})
        self.assertEqual(explore.previous_outcome(self.root, GAP)['attempt'], parent)

    def test_reusable_read_matches_exact_posted_context_and_excludes_private_held_reports(self):
        self.clear_fences()
        binding = {'mode': 'check', 'statement_sha256': 'a' * 64, 'imports_sha256': 'b' * 64}
        different_imports = {**binding, 'imports_sha256': 'c' * 64}
        promising = {'disposition': 'promising', **PREMISE}

        def complete(name, context, result):
            scout_report = scout_with_helper(REPORT, {**PREMISE, 'first_check': f'Independent check: {name}.'})
            parent = self.scout_report(name, report=scout_report, capsule=json.dumps({'target_binding': context}))
            claim = self.cli('claim', SESSION, '--lane', 'execute')
            self.cli('record', SESSION, claim['id'], name, 'Executor')
            self.cli('settle', SESSION, claim['id'], name, 'completed', stdin=json.dumps(result).encode())
            return {'parent_id': parent, 'id': claim['id'], 'report': result}

        exact = complete('exact', binding, promising)
        other = complete('different-imports', different_imports, {**promising, 'finding': 'Other context.'})
        complete('no-route', binding, {**promising, 'disposition': 'no-route'})
        held = self.held('private')
        self.cli('claim', SESSION, '--lane', 'execute')
        self.cli('record', SESSION, held['id'], 'private-job', 'Executor')
        self.cli('settle', SESSION, held['id'], 'private-job', 'completed',
                 stdin=json.dumps({**promising, 'finding': 'Private held result.'}).encode())
        self.assertEqual(explore.reusable_for(self.work, gap=GAP, binding=binding), exact)
        self.assertEqual(explore.reusable_for(self.work, gap=GAP, binding=different_imports), other)
        self.assertIsNone(explore.reusable_for(self.work, gap=GAP,
                                               binding={**binding, 'statement_sha256': 'd' * 64}))
        self.assertIsNone(explore.reusable_for(self.work, gap=GAP, binding={**binding, 'mode': 'refute'}))
        self.assertIsNone(explore.reusable_for(self.work, gap='L-meta-1235', binding=binding))

    def test_executor_does_not_reserve_accepted_or_desk_terminal_targets(self):
        self.clear_fences(blobs={frontier.proof_path(GAP): 'a' * 40})
        parent = self.scout_report('now-accepted')
        self.held('accepted')
        terminal_gap = 'L-meta-3456'
        terminal = explore.enqueue_held(self.work, gap=terminal_gap, run=self.run_path('terminal'),
                                        revision=0, premise=PREMISE)
        desk_opportunities._record_settlement(self.root, terminal_gap, 'desk-terminal', 'a' * 40, '', 7)
        scope = {'run': self.run_path('terminal'), 'revision': 0}
        self.assertEqual(self.cli('claim', SESSION, '--lane', 'execute'), {'state': 'idle'})
        self.assertEqual(self.status('accepted')['reason'], 'accepted-proof')
        self.assertEqual(explore.held_status(self.work, **scope)['reason'], 'desk-terminal')
        inbox = self.cli('inbox')
        self.assertNotIn(terminal['id'], inbox['active_ids'])
        derived = next(item for item in inbox['items'] if item['parent_id'] == parent)
        self.assertEqual((derived['phase'], derived['reason']), ('withdrawn', 'accepted-proof'))

    def test_only_completed_standalone_promises_are_queued(self):
        candidate = 'theorem specialGoal : F 4 = 9'
        capsule = json.dumps({'public_proposition': candidate})
        for n, (outcome, report) in enumerate((
                ('completed', {**REPORT, 'disposition': 'no-route'}),
                ('completed', {**REPORT, 'disposition': 'needs-evidence'}),
                ('failed', REPORT),
                ('completed', {**REPORT, 'first_check': 'Use lean/Special.lean.'}),
                ('completed', {**REPORT, 'first_check': 'Use L-meta-6666 as the goal.'}),
                ('completed', {**REPORT, 'finding': f'Exact proposition: {candidate}'}))):
            self.scout_report(n, report=report, capsule=capsule, outcome=outcome)
        self.assertEqual(self.cli('inbox')['lanes']['execute']['queued'], 0)
        self.assertEqual(self.cli('claim', SESSION, '--lane', 'execute'), {'state': 'idle'})
        routes = {item['id']: item.get('helper_route', {}).get('decision')
                  for item in self.cli('inbox')['items']}
        self.assertEqual([routes[n] for n in range(1, 7)],
                         ['not-promising', 'not-promising', None, 'not-standalone', 'not-standalone', 'exact-target'])

    def test_identical_standalone_premise_reuses_execution_only_for_same_binding(self):
        bound = {'mode': 'check', 'statement_sha256': 'a' * 64, 'imports_sha256': 'b' * 64}
        report = scout_with_helper(REPORT, PREMISE)
        duplicate = scout_with_helper({**REPORT, 'finding': 'A newer citation with the same premise.'}, PREMISE)
        changed = scout_with_helper(REPORT, {**PREMISE, 'limits': 'Requires a changed premise.'})
        parents = [
            self.scout_report('first', report=report, capsule=json.dumps({'target_binding': bound})),
            self.scout_report('duplicate', report=duplicate, capsule=json.dumps({'target_binding': bound})),
            self.scout_report('new premise', report=changed, capsule=json.dumps({'target_binding': bound})),
            self.scout_report('new binding', report=report, capsule=json.dumps({
                'target_binding': {**bound, 'imports_sha256': 'c' * 64}})),
        ]
        inbox = self.cli('inbox')
        self.assertEqual(inbox['lanes']['execute']['queued'], 3)
        routes = {r['id']: r['helper_route'] for r in inbox['items'] if r['lane'] == 'scout'}
        first, second, third, fourth = (routes[n] for n in parents)
        self.assertEqual(second, {'decision': 'duplicate', 'id': first['id']})
        self.assertEqual(len({first['id'], third['id'], fourth['id']}), 3)

    def test_promises_survive_backlog_without_backpressuring_scouts(self):
        parents = [self.scout_report(n, report={**REPORT, 'first_check': f'Check distinct case {n}.'})
                   for n in range(18)]
        self.clear_fences()
        self.assertEqual(self.cli('inbox')['lanes']['execute']['queued'], 18)
        first = self.cli('claim', SESSION, '--lane', 'execute')['id']
        second = self.cli('claim', SESSION, '--lane', 'execute')['id']
        page = self.cli('inbox', '--limit', 32)
        older = self.cli('inbox', '--before', page['next_before'])
        entries = {item['id']: item for item in page['items'] + older['items']}
        self.assertEqual([entries[ident]['parent_id'] for ident in (first, second)], parents[:2])

    def test_held_priority_stale_withdrawal_and_exact_private_delivery(self):
        derived = self.scout_report('derived')
        stale = self.held('old-run')
        first_held = self.held('first-held', revision=3)
        second_held = self.held('second-held')
        self.assertEqual(self.cli('claim', SESSION, '--lane', 'execute'), {'state': 'idle'})  # Standby.
        current = {(str(self.run_path('first-held')), 3), (str(self.run_path('second-held')), 0)}
        self.clear_fences(lambda work, run, revision: work == self.work and (run, revision) in current)
        first = self.cli('claim', SESSION, '--lane', 'execute')
        first_route = {'run': str(self.run_path('first-held')), 'revision': 3}
        self.assertEqual(first, {'state': 'invoking', 'id': first_held['id'],
                                 'capsule': PREMISE_CAPSULE, 'route': first_route})
        self.assertEqual(self.status('old-run')['id'], stale['id'])
        self.assertEqual(self.status('old-run')['state'], 'withdrawn')
        self.assertEqual(self.status('old-run')['reason'], 'stale-held-run')
        self.assertIsNone(self.status('old-run')['claimed_at'])
        second = self.cli('claim', SESSION, '--lane', 'execute')
        self.assertEqual(second['id'], second_held['id'])
        later = self.cli('claim', SESSION, '--lane', 'execute')
        self.assertNotIn('route', later)
        entries = {item['id']: item for item in self.cli('inbox')['items']}
        self.assertEqual(entries[later['id']]['parent_id'], derived)
        ident = first['id']
        self.cli('record', SESSION, ident, 'first-job', 'Executor')
        self.cli('record', SESSION, second['id'], 'second-job', 'Executor')
        result = {'disposition': 'promising', **PREMISE, 'finding': 'Private helper proof sketch for strict subsets.'}
        private = json.dumps(result).encode()
        rejected = {**result, 'limits': f'Read {self.run_path("secret-path")}'}
        err = self.cli('settle', SESSION, ident, 'first-job', 'completed', stdin=json.dumps(rejected).encode(),
                       code=3)['stderr']
        self.assertNotIn('secret-path', err)
        self.assertEqual(self.cli('settle', SESSION, ident, 'first-job', 'completed', stdin=private),
                         {'state': 'completed', 'route': first_route})
        current.remove((str(self.run_path('second-held')), 0))  # Lease/revision became ineligible.
        self.assertEqual(self.cli('settle', SESSION, second['id'], 'second-job', 'completed', stdin=private),
                         {'state': 'completed'})
        self.assertEqual(self.status('first-held'), {'state': 'idle'})
        self.assertEqual(self.status('other-run', 3), {'state': 'idle'})
        exact = self.status('first-held', 3)
        self.assertEqual((exact['state'], exact['id'], exact['report']), ('completed', ident, result))
        self.assertEqual(self.held('first-held', revision=3), {'state': 'completed', 'id': ident})
        for stamp in ('queued_at', 'claimed_at', 'recorded_at', 'settled_at'):
            self.assertIsInstance(exact[stamp], float)
        self.assertNotIn(result['finding'], json.dumps(self.cli('inbox')))
        self.assertNotIn(first_route['run'], json.dumps(self.cli('inbox')))
        self.assertNotIn(result['finding'], json.dumps(explore.previous_outcome(self.root, GAP)))

    def test_held_key_is_exact_immutable_and_input_is_bounded(self):
        self.assertEqual(self.status('not-present'), {'state': 'idle'})
        self.assertFalse(self.root.exists())
        invalid = [('relative', 0, PREMISE), (self.run_path('..'), 0, PREMISE),
                   (self.work / 'other' / 'run', 0, PREMISE), (self.run_path('name'), True, PREMISE),
                   (self.run_path('name'), -1, PREMISE), (self.run_path('name'), 2 ** 53, PREMISE),
                   (self.run_path(SESSION), 0, PREMISE), (self.run_path('name'), 0, 'not structured'),
                   (self.run_path('name'), 0, {**PREMISE, 'limits': ' '}),
                   (self.run_path('name'), 0, {**PREMISE, 'limits': 'See /tmp/private'}),
                   (self.run_path('name'), 0, {**PREMISE, 'limits': 'lease_id: special-value'}),
                   (self.run_path('name'), 0, {**PREMISE, 'limits': 'x' * 43}),
                   (self.run_path('name'), 0, {**PREMISE, 'limits': '∃' * 342})]
        for run, revision, premise in invalid:
            with self.subTest(run=run, revision=revision), self.assertRaises(ValueError):
                explore.enqueue_held(self.work, gap=GAP, run=run, revision=revision, premise=premise)
        self.assertFalse(self.root.exists())
        with ThreadPoolExecutor(max_workers=6) as workers:
            receipts = list(workers.map(lambda _: self.held('name', now=4), range(12)))
        self.assertEqual(receipts, [receipts[0]] * 12)
        self.assertEqual(self.status('name')['queued_at'], 4.0)
        self.assertNotEqual(self.held('name', revision=1)['id'], receipts[0]['id'])
        with self.assertRaisesRegex(ValueError, 'different premise'):
            self.held('name', premise={**PREMISE, 'limits': 'Private different text.'})
        self.assertEqual(self.held('name'), receipts[0])

    def test_lane_caps_survive_restart_and_turn_over_independently(self):
        self.clear_fences()
        for n in range(6):
            self.held(f'run-{n}')
            self.assertTrue(self.enqueue(n, gap=f'L-meta-{7000 + n}'))
        with ThreadPoolExecutor(max_workers=8) as workers:
            sessions = [f'main-{n}' for n in range(8)]
            results = list(workers.map(
                lambda session: explore._claim(self.root, session, work=self.work, lane='execute'), sessions))
        executions = [(session, result['id']) for session, result in zip(sessions, results)
                      if result['state'] == 'invoking']
        self.assertEqual(len(executions), 3)
        self.assertEqual(self.cli('claim', NEXT_SESSION, '--lane', 'execute'), {'state': 'idle'})
        first = explore.claim(self.root, SESSION)['id']
        explore.claim(self.root, SESSION)
        self.assertEqual(explore.claim(self.root, NEXT_SESSION), {'state': 'idle'})
        self.cli('record', SESSION, first, 'unrelated-scout', 'Scout')
        self.cli('settle', SESSION, first, 'unrelated-scout', 'cancelled')
        self.assertEqual(self.cli('claim', NEXT_SESSION, '--lane', 'execute'), {'state': 'idle'})
        self.assertEqual(explore.claim(self.root, NEXT_SESSION)['state'], 'invoking')
        owner, ident = executions[0]
        self.cli('resolve', NEXT_SESSION, ident, 'Cannot restart the previous invocation.', code=2)
        self.cli('resolve', owner, ident, 'Confirmed the previous invocation cannot start.')
        new = self.cli('claim', NEXT_SESSION, '--lane', 'execute')
        self.assertEqual(new['state'], 'invoking')
        self.assertNotIn(new['id'], [ident for _, ident in executions])
        self.assertEqual(explore.claim(self.root, NEXT_SESSION), {'state': 'idle'})


if __name__ == '__main__':
    unittest.main()
