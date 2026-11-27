"""Replay the public frontier offline through the production Git and journal readers."""
from argparse import Namespace
from concurrent.futures import wait
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from threading import Event
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import brief
import frontier
import frontier_analyze
import frontier_grants
import frontier_prs
import frontier_read
import frontier_sources as sources


OUTSIDE = 'lean/PEqualNP/Outside/'
ALPHA = OUTSIDE + 'L_meta_101.lean'
BETA = OUTSIDE + 'L_meta_102.lean'
VALUE_CUT = OUTSIDE + 'V_meta_9507__k4.lean'
CUT = OUTSIDE + 'R_meta_102_1.lean'
RESEARCH = 'notes/note-1-proof-method.md'
HEAD_A, HEAD_B = 'a' * 40, 'b' * 40
BLOB_A, BLOB_B = '1' * 40, '2' * 40
RAW = 'untrusted-frontier-prose'


class FrontierReplay(unittest.TestCase):
    def setUp(self):
        scratch = frontier.WORK / 'verify'
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        fixture = tempfile.TemporaryDirectory(prefix='frontier-test.', dir=scratch)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.store = self.root / 'main.git'
        self.git('init', '--bare', '--quiet', '--object-format=sha1', '--template=')
        self.tip = None
        self.now = 1_800_000_000
        self.main_unavailable = False
        self.pr_unavailable = False
        self.listed = []
        self.prs = {}
        self.files = {}
        self.comments = {}
        self.hub_result = [], {'status': 'unavailable'}
        self.hub_known = []
        self.start_patch(frontier, 'hub_snapshot', self.hub_snapshot)
        self.start_patch(sources, '_fetch_main', self.fetch_main)
        self.start_patch(sources, '_pr_get', self.pr_get)
        self.start_patch(frontier.time, 'time', lambda: self.now)

    def start_patch(self, target, name, value):
        mocked = patch.object(target, name, value)
        mocked.start()
        self.addCleanup(mocked.stop)

    def git(self, *args, data=b''):
        env = dict(PATH=os.environ.get('PATH', os.defpath), HOME='/dev/null', LC_ALL='C',
                   GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null', GIT_ALLOW_PROTOCOL='',
                   GIT_AUTHOR_NAME='Frontier Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                   GIT_COMMITTER_NAME='Frontier Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')
        return subprocess.run(['git', '--git-dir', str(self.store), *args], input=data,
                              capture_output=True, check=True, env=env, timeout=10).stdout.decode().strip()

    def commit(self, proofs, *, note=None, toolchain=None):
        blobs = {path: self.git('hash-object', '-w', '--stdin', data=content)
                 for path, content in proofs.items()}
        leaves = ''.join(f'100644 blob {blob}\t{path.removeprefix(OUTSIDE)}\n' for path, blob in blobs.items())
        tree = self.git('mktree', data=leaves.encode())
        if leaves:
            for directory in ('Outside', 'PEqualNP', 'lean'):
                data = f'040000 tree {tree}\t{directory}\n'
                if directory == 'PEqualNP' and toolchain is not None:
                    blob = self.git('hash-object', '-w', '--stdin', data=toolchain)
                    data += f'100644 blob {blob}\tlean-toolchain\n'
                tree = self.git('mktree', data=data.encode())
        parents = ['-p', self.tip] if self.tip else []
        if note is not None:
            note_blob = self.git('hash-object', '-w', '--stdin', data=note)
            note_tree = self.git('mktree', data=f'100644 blob {note_blob}\t{Path(RESEARCH).name}\n'.encode())
            lean_tree = self.git('ls-tree', tree)
            tree = self.git('mktree', data=(lean_tree + '\n' if lean_tree else '').encode()
                            + f'040000 tree {note_tree}\tnotes\n'.encode())
        self.tip = self.git('commit-tree', tree, *parents, '-m', 'Fixture main')
        self.git('update-ref', 'refs/heads/main', self.tip)
        return self.tip, blobs

    def fetch_main(self, store):
        self.assertEqual(store, self.store)
        if self.main_unavailable:
            raise sources.SourceError('fixture main transport unavailable')
        return self.git('rev-parse', '--verify', 'refs/heads/main')

    def hub_snapshot(self, known):
        self.hub_known.append(known)
        return self.hub_result

    def set_pr(self, number, path, head, blob, *, merged=False):
        stem = Path(path).stem
        self.prs[number] = {
            'number': number, 'state': 'closed' if merged else 'open', 'merged': merged,
            'changed_files': 1, 'comments': 0, 'updated_at': '2026-01-01T00:00:00Z',
            'title': f'{stem} {RAW}', 'body': RAW,
            'base': {'ref': 'main', 'sha': self.tip, 'repo': {'full_name': sources.REPO}},
            'head': {'ref': f'{stem}-{RAW}', 'sha': head},
        }
        self.files[number] = [{'filename': path, 'status': 'added', 'sha': blob, 'patch': RAW}]

    def pr_get(self, endpoint, _):
        if self.pr_unavailable:
            raise sources._PRFailure()
        url = urlsplit(endpoint)
        if url.path == '/pulls':
            if parse_qs(url.query).get('page', ['1']) != ['1']:
                return []
            fields = ('number', 'state', 'title', 'body', 'base', 'head', 'updated_at')
            return [{field: self.prs[number][field] for field in fields} for number in self.listed]
        parts = url.path.strip('/').split('/')
        if parts[0] == 'pulls' and len(parts) == 2:
            return self.prs[int(parts[1])]
        if parts[0] == 'pulls' and parts[2:] == ['files']:
            return self.files[int(parts[1])]
        if parts[0] == 'issues' and parts[2:] == ['comments']:
            return self.comments.get(int(parts[1]), [])
        self.fail(f'unexpected public API route: {endpoint}')

    def scan(self, elapsed=601):
        self.now += elapsed
        frontier.scan(self.root)
        with frontier.journal(self.root) as db:
            return frontier.inbox(db, 32)

    def command(self, *args, exit_code=0):
        out, err = io.StringIO(), io.StringIO()
        previous_umask = os.umask(0o077)
        try:
            with patch('sys.argv', ['frontier.py', '--state-dir', str(self.root), *map(str, args)]), \
                    redirect_stdout(out), redirect_stderr(err):
                if exit_code:
                    with self.assertRaises(SystemExit) as exc:
                        frontier.main()
                    self.assertEqual(exc.exception.code, exit_code, err.getvalue())
                else:
                    frontier.main()
        finally:
            os.umask(previous_umask)
        return out.getvalue()

    def rows(self, inbox, kind):
        return [row for row in inbox['observations'] if row['kind'] == kind]

    def assert_identity(self, row, **expected):
        self.assertEqual({key: row[key] for key in expected}, expected)

    def review_core(self, pin):
        self.command('bootstrap')
        note = self.root / 'reviewed.txt'
        note.write_text('A fixture showing a reusable proof method.', encoding='utf-8')
        self.command('record', 'Fixture method', note, '--core', '--source', f'{pin}:{ALPHA}')
        self.command('bootstrap', '--caught-up')

    def watch_until_idle(self):
        class Idle(Exception):
            pass

        with (patch.object(frontier_analyze, 'DEFAULT', self.root),
              patch.object(frontier_analyze, 'time') as clock,
              redirect_stdout(io.StringIO()), self.assertRaises(Idle)):
            clock.sleep.side_effect = Idle
            frontier_analyze.watch()
        return json.loads(self.command('resume'))

    def test_accepted_progress_is_independent_of_advisory_availability(self):
        tip_a, blobs_a = self.commit({ALPHA: f'-- {RAW}\n'.encode()})
        self.pr_unavailable = True
        inbox = self.scan()
        self.assertEqual(inbox['advisory']['status'], 'unavailable')
        self.assertEqual(inbox['accepted']['status'], 'current')
        accepted, = self.rows(inbox, 'accepted')
        self.assert_identity(accepted, path=ALPHA, blob=blobs_a[ALPHA], tip=tip_a)
        advisory_attempt = inbox['advisory']['attempt']

        tip_b, blobs_b = self.commit({ALPHA: b'-- modified\n'})
        inbox = self.scan(elapsed=180)
        self.assertEqual(inbox['advisory']['status'], 'unavailable')
        self.assertEqual(inbox['advisory']['attempt'], advisory_attempt)
        accepted, = self.rows(inbox, 'accepted')
        self.assert_identity(accepted, path=ALPHA, blob=blobs_b[ALPHA], tip=tip_b, change='modified')
        self.assertEqual(self.rows(inbox, 'advisory'), [])

        tip_c, blobs_c = self.commit({ALPHA: b'-- modified\n', VALUE_CUT: b'-- accepted by main\n'})
        self.main_unavailable = True
        self.pr_unavailable = False
        self.set_pr(77, VALUE_CUT, HEAD_A, BLOB_A, merged=True)
        self.listed = [77]
        inbox = self.scan()
        self.assert_identity(inbox['accepted'], status='stale', tip=tip_b)
        self.assertEqual(self.git('rev-parse', 'refs/frontier/accepted-main'), tip_b)
        stale, = self.rows(inbox, 'accepted')
        self.assertEqual(stale, accepted)
        advisory, = self.rows(inbox, 'advisory')
        self.assert_identity(advisory, path=VALUE_CUT, number=77, head=HEAD_A, blob=BLOB_A, state='merged')

        self.main_unavailable = False
        self.pr_unavailable = True
        inbox = self.scan()
        self.assert_identity(inbox['accepted'], status='current', tip=tip_c)
        self.assertEqual(self.git('rev-parse', 'refs/frontier/accepted-main'), tip_c)
        self.assertEqual(inbox['advisory']['status'], 'unavailable')
        by_path = {row['path']: row for row in self.rows(inbox, 'accepted')}
        self.assertEqual(set(by_path), {ALPHA, VALUE_CUT})
        self.assertEqual(by_path[ALPHA], accepted)
        self.assert_identity(by_path[VALUE_CUT], blob=blobs_c[VALUE_CUT], tip=tip_c, change='added')
        self.assertNotIn(RAW, json.dumps(inbox))
        with frontier.journal(self.root) as db:
            current, original = frontier.history(db, 'L-meta-101', None, 8)['observations']
        self.assertEqual(current, accepted)
        self.assert_identity(original, current=False, path=ALPHA, blob=blobs_a[ALPHA], tip=tip_a)

    def test_backlog_advances_through_exact_catalog_checkpoints(self):
        def proof(path, proposition):
            return f'theorem {Path(path).stem} : {proposition} := by trivial\n'.encode()

        alpha = proof(ALPHA, 'True')
        beta = proof(BETA, 'True')
        cut = proof(CUT, 'True')
        value = proof(VALUE_CUT, 'True')
        self.commit({ALPHA: alpha})
        self.scan()
        self.command('bootstrap')

        pin_a, blobs_a = self.commit({ALPHA: proof(ALPHA, '1 = 1'), BETA: beta})
        pin_b, blobs_b = self.commit({ALPHA: proof(ALPHA, '2 = 2'), BETA: beta, CUT: cut})
        pin_c, _ = self.commit({ALPHA: proof(ALPHA, '2 = 2'), BETA: beta, CUT: cut,
                                VALUE_CUT: value})
        final, _ = self.commit({ALPHA: proof(ALPHA, '2 = 2'), CUT: cut, VALUE_CUT: value})
        # Model interruption after recording the verified Git ref but before
        # the journal advances. Replaying older slices must not rewind it.
        self.git('update-ref', 'refs/frontier/accepted-main', pin_c)
        with patch.multiple(sources, MAIN_BATCH_COMMITS=4, MAIN_BATCHES_PER_SCAN=2,
                            MAIN_CHANGE_LIMIT=2):
            partial = self.scan()
            self.assert_identity(partial['accepted'], status='catching-up', tip=pin_b,
                                 fetched_tip=final, remaining_first_parent=2, checkpoints=2)
            self.assert_identity(partial['catalog'], status='current', pin=pin_b)
            self.assertEqual(self.git('rev-parse', 'refs/frontier/accepted-main'), pin_c)
            historical = frontier.lookup(self.root, 'catalog', 'L-meta-101', pin=pin_a)
            self.assertEqual(historical['rows'][0]['blob'], blobs_a[ALPHA])
            latest = frontier.lookup(self.root, 'catalog', 'L-meta-101')
            self.assertEqual(latest['rows'][0]['blob'], blobs_b[ALPHA])

            complete = self.scan()
            self.assert_identity(complete['accepted'], status='current', tip=final,
                                 fetched_tip=final, remaining_first_parent=0)
            self.assert_identity(complete['catalog'], status='current', pin=final)
            self.assertEqual(self.git('rev-parse', 'refs/frontier/accepted-main'), final)
            current = frontier.lookup(self.root, 'catalog', 'L-meta-102')['rows']
            self.assertEqual([row['path'] for row in current], [CUT])
            historical = frontier.lookup(self.root, 'catalog', 'L-meta-102', pin=pin_b)['rows']
            self.assertEqual({row['path']: row['blob'] for row in historical},
                             {BETA: blobs_b[BETA], CUT: blobs_b[CUT]})
            history = frontier.lookup(self.root, 'history', 'L-meta-101')['observations']
            self.assertEqual([row['tip'] for row in history[:2]], [pin_b, pin_a])

    def test_only_sol_lookup_can_read_prepared_grant_fields(self):
        pin, _ = self.commit({ALPHA: b'theorem L_meta_101 : True := by trivial\n'})
        with frontier.journal(self.root, write=True):
            pass
        token = 'private-test-receipt-token'
        posted = {'id': 'L-meta-101', 'module': 'PEqualNP.Outside.L_meta_101', 'file': ALPHA,
                  'kind': 'refute', 'statement': '∀ n : Nat, n = n', 'imports': ['PEqualNP.Defs'],
                  'level': 'hard', 'lease': token, 'sketch': RAW, 'search_assignment': {'shard': 9}}
        self.assertTrue(frontier_grants.publish(self.root, posted, pin, token))
        projection = frontier_read.read_grant(self.root, posted['id'])['grant']
        self.assertEqual((projection['kind'], projection['statement'], projection['proof_pin']),
                         ('refute', posted['statement'], pin))
        self.assertEqual(projection['source'], 'prepared-posted-target-not-lease-status')
        self.assertNotIn(token, json.dumps(projection))
        self.assertNotIn(RAW, json.dumps(projection))
        self.assertFalse(set(projection) & {'lease', 'sketch', 'search_assignment', 'receipt', 'expiry'})
        self.assertEqual(frontier_read.read_page(self.root, 'prepared-grant', posted['id'])['reason'], 'invalid')
        self.assertEqual(frontier_read.read_grant(self.root, '../operator-only')['state'], 'unavailable')
        self.assertFalse(frontier_grants.publish(self.root, {**posted, 'statement': 'True -- ' + token}, pin, token))

    def test_cold_resume_and_worker_lookup_do_not_need_a_model_session(self):
        pin, blobs = self.commit({ALPHA: b'theorem L_meta_101 : True := by trivial\n'})
        self.pr_unavailable = True
        self.scan()
        self.command('bootstrap')
        method = self.root / 'reviewed.txt'
        method.write_text('Transfer only when the target is closed and its proposition is True.', encoding='utf-8')
        result = json.loads(self.command('record', 'Closed proposition method', method,
                                         '--core', '--source', f'{pin}:{ALPHA}'))
        self.command('bootstrap', '--caught-up')
        attempt = 'accepted-1-1'
        directory = self.root / 'attempts' / attempt
        directory.mkdir(parents=True)
        update = directory / 'parent-update.json'
        report = {'attempt': attempt, 'headline': 'Known proof', 'impact': 'Check the exact proposition first.'}
        update.write_text(json.dumps(report))
        state = self.root / 'analysis-cursor.json'
        state.write_text('{"accepted":1,"advisory":0}')
        (self.root / 'analysis-advisory.json').write_text(
            '{"phase":"in-flight","attempt":"advisory-2-2","first":2,"last":2}')

        # Fresh commands and the actual child-process reader, without starting Sol.
        cli = ['python3', str(frontier.WORK.parent / 'frontier.py'), '--state-dir', str(self.root)]
        def cold_resume():
            return json.loads(subprocess.check_output(cli + ['resume', '--limit', '1']))

        resumed = cold_resume()
        saved, = resumed['unread_alerts']
        self.assertEqual(resumed['core']['pin'], pin)
        self.assertEqual(resumed['analysis_cursors'], {'accepted': 1, 'accepted-live': None, 'advisory': 0})
        self.assertIsNone(resumed['analysis_accepted_cutoff'])
        self.assertEqual(resumed['analysis_activity']['advisory']['attempt'], 'advisory-2-2')
        self.assertEqual(resumed['sources']['advisory']['status'], 'unavailable')
        self.assertEqual(saved['attempt'], attempt)
        page = frontier_read.read_page(self.root, 'catalog', 'L-meta-101', pin=pin)
        self.assertEqual(page['pin'], pin)
        self.assertEqual([(row['path'], row['blob']) for row in page['rows']], [(ALPHA, blobs[ALPHA])])

        receipt = self.root / 'operator-only.json'
        token = 'fixture-token-not-in-brief'
        receipt.write_text(json.dumps({'lease': {'id': token}, 'gap': {
            'id': 'L-meta-102', 'module': 'PEqualNP.Outside.L_meta_102', 'file': BETA,
            'statement': 'True', 'imports': [],
        }}))
        args = Namespace(receipt=receipt, checkout=self.store, ref=pin, evidence=None,
                         frontier_note=(result['note'],),
                         frontier_premise=(str(result['note']), 'Check that the proposition is closed.'))
        with patch.object(frontier, 'DEFAULT', self.root):
            handoff = brief.brief(args)
            self.assertIn(method.read_text(), handoff)
            self.assertIn('Check that the proposition is closed.', handoff)
            self.assertIn(blobs[ALPHA], handoff)
            self.assertNotIn(token, handoff)
            args.ref, _ = self.commit({ALPHA: b'theorem L_meta_101 : True := True.intro\n'})
            stale = brief.brief(args)
        self.assertNotIn(method.read_text(), stale)
        self.assertNotIn('Check that the proposition is closed.', stale)
        self.assertIn('source missing or changed at this proof pin', stale)

        subprocess.run(cli + ['alert-review', attempt, saved['revision'], 'retained'], check=True)
        self.assertEqual(cold_resume()['unread_alerts'], [])
        update.write_text(json.dumps({**report, 'impact': 'The alert now calls for a different check.'}))
        self.command('alert-review', attempt, saved['revision'], 'applied', exit_code=1)
        self.assertNotEqual(cold_resume()['unread_alerts'][0]['revision'], saved['revision'])

    def test_publications_seed_across_cutover_and_keep_exact_revisions(self):
        proofs = {ALPHA: b'theorem L_meta_101 : True := by trivial\n'}
        old, _ = self.commit(proofs, note=RAW.encode())
        # Simulate the existing cursor already past the publication.
        with frontier.journal(self.root, write=True) as db:
            frontier.put(db, 'accepted_tip', old)
        one = {'resource': 'map', 'ref': 'data/map/overview.111111111111.json',
               'summary': {'programs': []}}
        self.hub_result = [one], {'status': 'current'}
        self.scan()
        a, = frontier_read.read_page(self.root, 'research', RESEARCH)['observations']
        self.assert_identity(a, tip=old, change='present', artifact='research-note')
        self.assertNotIn(RAW, json.dumps(a))
        self.assertEqual(self.hub_known, [{}])
        self.assertEqual(json.loads(self.command('hub', 'map'))['observations'][0]['ref'], one['ref'])

        changed, _ = self.commit(proofs, note=b'revised method')
        self.hub_result = [], {'status': 'unavailable', 'failed': ['map']}
        self.scan()
        publications = json.loads(self.command('research', RESEARCH))['observations']
        self.assert_identity(publications[0], tip=changed, change='modified')
        self.assert_identity(publications[1], seq=a['seq'], current=False)
        self.assertEqual(self.hub_known[-1], {'map': one['ref']})
        self.assertEqual(json.loads(self.command('resume'))['sources']['hub']['status'], 'unavailable')
        self.assertEqual(json.loads(self.command('hub', 'map'))['observations'][0]['ref'], one['ref'])

    def test_settled_advisory_push_requires_an_exact_assigned_blob_match(self):
        text = b'theorem example : True := by trivial\n'
        _, blobs = self.commit({ALPHA: text, BETA: text})
        self.set_pr(77, ALPHA, HEAD_A, blobs[ALPHA], merged=True)
        self.listed = [77]
        inbox = self.scan()
        advisory, = self.rows(inbox, 'advisory')
        accepted = {row['path']: row for row in self.rows(inbox, 'accepted')}
        scope = [advisory]
        batch = frontier_analyze.batch_name(scope)
        saved = self.root / 'attempts' / batch / 'native'
        saved.mkdir(parents=True)
        result = saved / 'FrontierAnalyst.json'
        result.with_suffix('.jsonl').write_text(json.dumps({
            'type': 'session_init', 'agent': 'frontier-analyst', 'resolvedModel': frontier_analyze.MODEL,
            'spawns': 'frontier-specialist', 'mountedTools': [],
            'tools': ['task', 'yield', 'frontier_lookup', 'frontier_grant'],
        }) + '\n')

        def settle(*citations):
            result.write_text(json.dumps({
                'batch_id': batch, 'attempt_id': batch,
                'parent_update': {'headline': 'Exact blob corroborated', 'impact': 'Review before reuse.'},
                'evidence': [{'observation_id': str(row['seq']), 'channel': row['kind']} for row in citations],
            }))
            return frontier_analyze._settle_result(self.root, batch, batch, scope)

        with self.assertRaisesRegex(ValueError, 'requires at least one assigned'):
            settle(accepted[ALPHA])
        with self.assertRaisesRegex(ValueError, 'does not corroborate'):
            settle(advisory, accepted[BETA])  # Same blob, different path.
        with self.assertRaisesRegex(ValueError, 'wrong channel'):
            settle({**advisory, 'kind': 'accepted'}, accepted[ALPHA])
        self.assertFalse((saved.parent / 'complete.json').exists())
        report = settle(advisory, accepted[ALPHA])
        assert report is not None
        self.assertEqual([claim['channel'] for claim in report['evidence']], ['advisory', 'accepted'])
        self.assertTrue(json.loads((saved.parent / 'complete.json').read_text())['push'])

        self.commit({ALPHA: b'-- changed at new pin\n', BETA: text})
        self.scan()
        with self.assertRaisesRegex(ValueError, 'does not corroborate'):
            frontier_analyze._check_scope(self.root, report['evidence'], scope)

    def test_ready_accepted_backlog_drains_while_advisory_is_blocked(self):
        files = {f'{OUTSIDE}L_meta_{i}.lean': f'theorem example_{i} : True := by trivial\n'.encode()
                 for i in range(101, 110)}
        pin, blobs = self.commit(files)
        self.set_pr(77, ALPHA, HEAD_A, blobs[ALPHA], merged=True)
        self.listed = [77]
        inbox = self.scan()
        self.review_core(pin)
        accepted = self.rows(inbox, 'accepted')
        advisory, = self.rows(inbox, 'advisory')
        self.assertEqual(len(accepted), 9)
        advisory_started, next_accepted = Event(), Event()
        processed = []

        def run(rows, attempt):
            if rows[0]['kind'] == 'advisory':
                advisory_started.set()
                if not next_accepted.wait(5):
                    raise AssertionError('advisory prevented the next accepted batch')
                raise ValueError('advisory needs reconciliation')
            self.assertTrue(advisory_started.wait(5))
            processed.extend(row['seq'] for row in rows)
            if len(processed) == len(accepted):
                next_accepted.set()

        with patch.object(frontier_analyze, 'run_batch', run):
            resumed = self.watch_until_idle()
        self.assertEqual(processed, sorted(row['seq'] for row in accepted))
        cutoff = max(processed)
        self.assertLess(cutoff, advisory['seq'])
        self.assertEqual(resumed['analysis_accepted_cutoff'], cutoff)
        self.assertEqual(resumed['analysis_cursors'], {'accepted': cutoff, 'accepted-live': cutoff, 'advisory': 0})
        self.assertEqual(set(resumed['analysis_activity']), {'advisory'})
        paused = resumed['analysis_activity']['advisory']
        self.assertEqual((paused['phase'], paused['first']), ('needs-reconciliation', advisory['seq']))

    def test_live_accepted_runs_while_backfill_is_in_flight_and_keeps_its_cutoff(self):
        original = {ALPHA: b'-- still pending\n', BETA: b'-- will be superseded\n'}
        pin, _ = self.commit(original)
        self.scan()
        self.review_core(pin)
        recent = {**original, BETA: b'-- reviewed just before the split\n'}
        self.commit(recent)
        accepted = {row['path']: row['seq'] for row in self.rows(self.scan(), 'accepted')}
        backlog, cutoff = accepted[ALPHA], accepted[BETA]
        self.command('ack', 'retained', cutoff)
        live_started = Event()
        live = []
        calls = []

        def wait_and_collect(jobs, **kwargs):
            if not live:
                # The live lane had no work at its first probe; the collector can
                # append work while the only active native request is backfill.
                self.assertEqual(len(jobs), 1)
                self.assertEqual(kwargs['timeout'], frontier_analyze.IDLE_CHECK)
                before = json.loads(self.command('resume'))
                self.assertEqual(before['analysis_accepted_cutoff'], cutoff)
                self.assertEqual(before['analysis_cursors'], {'accepted': 0, 'accepted-live': cutoff, 'advisory': 0})
                self.assertEqual(set(before['analysis_activity']), {'accepted'})
                self.commit({**recent, CUT: b'-- first live observation\n'})
                live.extend(row['seq'] for row in self.rows(self.scan(), 'accepted') if row['path'] == CUT)
                self.assertEqual(len(live), 1)
            return wait(jobs, **kwargs)

        def analyze(batch, attempt, capsule, *, scope):
            seqs = tuple(row['seq'] for row in scope)
            self.assertTrue(all(row['kind'] == 'accepted' for row in scope))
            self.assertEqual(batch, f'accepted-{seqs[0]}-{seqs[-1]}')
            self.assertEqual(attempt, batch)
            self.assertIn('Typed accepted Git observations', capsule)
            calls.append(seqs)
            if seqs == (backlog,):
                self.assertTrue(live_started.wait(10), 'live work waited on backfill')
            elif seqs == tuple(live):
                during = json.loads(self.command('resume'))
                self.assertEqual(set(during['sources']), {'accepted', 'advisory', 'hub'})
                self.assertEqual(set(during['analysis_activity']), {'accepted', 'accepted-live'})
                self.assertEqual(during['analysis_activity']['accepted-live']['attempt'], attempt)
                live_started.set()

        with (patch.object(frontier_analyze, 'analyze', analyze),
              patch.object(frontier_analyze, 'wait', wait_and_collect)):
            drained = self.watch_until_idle()
        first_live, = live
        self.assertCountEqual(calls, [(backlog,), (first_live,)])
        self.assertLess(backlog, cutoff)
        self.assertLess(cutoff, first_live)
        self.assertEqual(drained['analysis_cursors'], {'accepted': backlog, 'accepted-live': first_live, 'advisory': 0})
        self.assertEqual(drained['analysis_activity'], {})

        self.commit({**recent, CUT: b'-- first live observation\n', VALUE_CUT: b'-- after restart\n'})
        second_live, = (row['seq'] for row in self.rows(self.scan(), 'accepted') if row['path'] == VALUE_CUT)
        with patch.object(frontier_analyze, 'analyze', analyze):
            restarted = self.watch_until_idle()
        self.assertCountEqual(calls, [(backlog,), (first_live,), (second_live,)])
        self.assertEqual(restarted['analysis_accepted_cutoff'], cutoff)
        self.assertEqual(restarted['analysis_cursors'], {'accepted': backlog, 'accepted-live': second_live,
                                                          'advisory': 0})

    def test_legacy_retained_attempt_reconciles_on_its_existing_cursor(self):
        pin, _ = self.commit({ALPHA: b'-- already processed\n', BETA: b'-- in flight at cutover\n'})
        first, last = sorted(row['seq'] for row in self.rows(self.scan(), 'accepted'))
        self.review_core(pin)
        name = f'accepted-{last}-{last}'
        old = {'accepted': first, 'advisory': 0}
        marker = {'attempt': name, 'first': last, 'last': last, 'phase': 'in-flight'}
        activity = self.root / 'analysis-accepted.json'
        frontier_analyze.save(self.root / 'analysis-cursor.json', old)
        frontier_analyze.save(activity, marker)
        retained = self.root / 'attempts' / name
        retained.mkdir(parents=True)

        with patch.object(frontier_analyze, 'run_batch', side_effect=AssertionError('unexpected replay')):
            stalled = self.watch_until_idle()
            self.assertEqual(stalled['analysis_cursors'], {**old, 'accepted-live': last})
            self.assertEqual(stalled['analysis_accepted_cutoff'], last)
            self.assertEqual(stalled['analysis_activity'], {'accepted': {**marker, 'phase': 'needs-reconciliation'}})
            frontier_analyze.save(retained / 'complete.json', {'push': False})
            recovered = self.watch_until_idle()
        self.assertEqual(recovered['analysis_accepted_cutoff'], last)
        self.assertEqual(recovered['analysis_cursors'], {'accepted': last, 'accepted-live': last, 'advisory': 0})
        self.assertEqual(recovered['analysis_activity'], {})
        self.assertTrue((retained / 'complete.json').is_file())

    def test_timeout_retry_preserves_failed_evidence_and_reconciles_the_new_attempt(self):
        backfill_name, name = 'accepted-832-839', 'accepted-840-847'
        backfill_activity = self.root / 'analysis-accepted.json'
        activity = self.root / 'analysis-accepted-live.json'
        phase = 'needs-reconciliation'
        backfill_marker = {'attempt': backfill_name, 'first': 832, 'last': 839, 'phase': phase}
        frontier_analyze.save(backfill_activity, backfill_marker)
        (self.root / 'attempts' / backfill_name).mkdir(parents=True)
        state = self.root / 'analysis-cursor.json'
        cursors = {'accepted': 831, 'accepted-live': 839, 'advisory': 0, 'accepted_cutoff': 839}
        frontier_analyze.save(state, cursors)
        marker = {'attempt': name, 'first': 840, 'last': 847, 'phase': phase}
        frontier_analyze.save(activity, marker)
        previous = self.root / 'attempts' / name
        previous.mkdir()
        frontier_analyze.save(previous / 'intent.json', {'batch': name, 'attempt': name})
        stderr = previous / 'stderr.log'
        stderr.write_text('unknown error\n')
        with self.assertRaisesRegex(ValueError, 'not the exact paused attempt'):
            frontier_analyze._retry(self.root, name + '-r1')
        with self.assertRaisesRegex(ValueError, 'no confirmed native cancellation'):
            frontier_analyze._retry(self.root, name)
        self.assertTrue(activity.is_file())
        stderr.write_text(frontier_analyze.NATIVE_TIMEOUT + '\n')
        frontier_analyze._retry(self.root, name)
        self.assertEqual(json.loads(state.read_text()), cursors)
        self.assertTrue((previous / 'cancelled-timeout.json').is_file())
        self.assertEqual(stderr.read_text(), frontier_analyze.NATIVE_TIMEOUT + '\n')
        self.assertFalse(activity.exists())
        self.assertEqual(json.loads(backfill_activity.read_text()), backfill_marker)
        with patch.object(frontier_analyze, 'DEFAULT', self.root):
            retry = frontier_analyze.batch_attempt(name)
        self.assertEqual(retry, name + '-r1')
        fresh = previous.with_name(retry)
        fresh.mkdir()
        frontier_analyze.save(activity, {**marker, 'attempt': retry, 'phase': 'in-flight'})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(frontier_analyze.reconcile_activity(self.root, state, cursors),
                             {'accepted', 'accepted-live'})
        self.assertEqual(json.loads(state.read_text()), cursors)
        frontier_analyze.save(fresh / 'complete.json', {'push': False})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(frontier_analyze.reconcile_activity(self.root, state, cursors), {'accepted'})
        self.assertEqual(json.loads(state.read_text()),
                         {'accepted': 831, 'accepted-live': 847, 'advisory': 0, 'accepted_cutoff': 839})
        self.assertFalse(activity.exists())
        self.assertEqual(json.loads(backfill_activity.read_text()), backfill_marker)

    def test_reviewed_retry_preserves_rejected_output_and_uses_a_new_attempt(self):
        batch, attempt = 'advisory-832-839', 'advisory-832-839-r1'
        activity = self.root / 'analysis-advisory.json'
        marker = {'attempt': attempt, 'first': 832, 'last': 839, 'phase': 'needs-reconciliation'}
        frontier_analyze.save(activity, marker)
        old = self.root / 'attempts' / attempt
        old.mkdir(parents=True)
        frontier_analyze.save(old / 'intent.json', {'batch': batch, 'attempt': attempt})
        result = old / 'native' / 'FrontierAnalyst.json'
        result.parent.mkdir()
        frontier_analyze.save(result, {'retained': 'rejected by the route validator'})
        with self.assertRaisesRegex(ValueError, 'expected bounded'):
            frontier_analyze._retry(self.root, attempt, reason='reviewed')
        frontier_analyze.save(old / 'parent-update.json', {'headline': 'already delivered'})
        evidence = 'Reviewed the exact terminated session and the rejected tool route.'
        with self.assertRaisesRegex(ValueError, 'push already exists'):
            frontier_analyze._retry(self.root, attempt, reason='reviewed', evidence=evidence)
        self.assertEqual(json.loads(activity.read_text()), marker)
        (old / 'parent-update.json').unlink()
        (old.parent / batch).mkdir()
        frontier_analyze.save(old.parent / batch / 'cancelled-timeout.json', {})
        frontier_analyze._retry(self.root, attempt, reason='reviewed', evidence=evidence)
        self.assertFalse(activity.exists())
        self.assertEqual(json.loads(result.read_text()), {'retained': 'rejected by the route validator'})
        self.assertEqual(json.loads((old / 'reviewed-retry.json').read_text())['evidence'], evidence)
        with patch.object(frontier_analyze, 'DEFAULT', self.root):
            self.assertEqual(frontier_analyze.batch_attempt(batch), 'advisory-832-839-r2')

    def test_confirmed_shutdown_retries_only_without_retained_output(self):
        pin, _ = self.commit({ALPHA: b'-- pending at shutdown\n'})
        backlog, = (row['seq'] for row in self.rows(self.scan(), 'accepted'))
        self.review_core(pin)
        self.commit({ALPHA: b'-- pending at shutdown\n', BETA: b'-- live at shutdown\n'})
        live, = (row['seq'] for row in self.rows(self.scan(), 'accepted') if row['path'] == BETA)
        state = self.root / 'analysis-cursor.json'
        cursors = {'accepted': 0, 'accepted-live': backlog, 'advisory': 0, 'accepted_cutoff': backlog}
        frontier_analyze.save(state, cursors)
        names = []
        for lane, seq in (('accepted', backlog), ('accepted-live', live)):
            name = f'accepted-{seq}-{seq}'
            names.append(name)
            path = self.root / 'attempts' / name
            path.mkdir(parents=True)
            frontier_analyze.save(self.root / f'analysis-{lane}.json',
                                  {'attempt': name, 'first': seq, 'last': seq, 'phase': 'needs-reconciliation'})
            frontier_analyze.save(path / 'intent.json', {'batch': name, 'attempt': name})
            (path / 'stderr.log').write_text('\n[Stopped by SIGHUP]\n[Recovery]\n')
            if lane == 'accepted-live':
                frontier_analyze.save(path / 'parent-update.json', {'attempt': name})
                with self.assertRaisesRegex(ValueError, 'retained analysis output'):
                    frontier_analyze._retry(self.root, name, reason='shutdown')
                (path / 'parent-update.json').unlink()
            frontier_analyze._retry(self.root, name, reason='shutdown')
            self.assertEqual(json.loads((path / 'cancelled-shutdown.json').read_text())['signal'], 'SIGHUP')
        self.assertEqual(json.loads(state.read_text()), cursors)

        calls = []

        def analyze(batch, attempt, capsule, *, scope):
            calls.append((batch, attempt, [row['seq'] for row in scope]))

        with patch.object(frontier_analyze, 'analyze', analyze):
            resumed = self.watch_until_idle()
        self.assertCountEqual(calls, [(name, name + '-r1', [seq]) for name, seq in zip(names, (backlog, live))])
        self.assertEqual(resumed['analysis_cursors'], {'accepted': backlog, 'accepted-live': live, 'advisory': 0})
        self.assertEqual(resumed['analysis_activity'], {})

    def test_no_start_recovery_requires_empty_native_streams(self):
        name = 'accepted-18-18'
        marker = self.root / 'analysis-accepted-live.json'
        frontier_analyze.save(marker, {'attempt': name, 'first': 18, 'last': 18, 'phase': 'needs-reconciliation'})
        path = self.root / 'attempts' / name
        path.mkdir(parents=True)
        frontier_analyze.save(path / 'intent.json', {'batch': name, 'attempt': name})
        (path / 'stderr.log').touch()
        (path / 'events.jsonl').write_text('{"type":"session_init"}\n')
        with self.assertRaisesRegex(ValueError, 'native start left evidence'):
            frontier_analyze._retry(self.root, name, reason='no-start')
        self.assertTrue(marker.exists())
        (path / 'events.jsonl').write_text('')
        frontier_analyze._retry(self.root, name, reason='no-start')
        self.assertFalse(marker.exists())
        with patch.object(frontier_analyze, 'DEFAULT', self.root):
            self.assertEqual(frontier_analyze.batch_attempt(name), name + '-r1')

    def test_requested_stop_settles_started_batch_without_launching_another(self):
        pin, _ = self.commit({ALPHA: b'-- accepted before stop\n'})
        first, = (row['seq'] for row in self.rows(self.scan(), 'accepted'))
        self.review_core(pin)
        stopping = Event()
        calls = []

        def analyze(batch, attempt, capsule, *, scope):
            calls.extend(row['seq'] for row in scope)
            stopping.set()
            self.commit({ALPHA: b'-- accepted before stop\n', BETA: b'-- accepted after stop\n'})
            self.scan()

        with (patch.object(frontier_analyze, 'DEFAULT', self.root),
              patch.object(frontier_analyze, 'analyze', analyze), redirect_stdout(io.StringIO())):
            frontier_analyze.watch(stopping.is_set)
        self.assertEqual(calls, [first])
        recovered = json.loads(self.command('resume'))
        self.assertEqual(recovered['analysis_cursors'], {'accepted': first, 'accepted-live': first, 'advisory': 0})
        self.assertEqual(recovered['analysis_activity'], {})

    def test_card_handoff_checks_exact_statement_and_current_revision(self):
        alpha = b'theorem L_meta_101 : True := by trivial\n'
        pin, blobs = self.commit({ALPHA: alpha, CUT: b'-- accepted reduction\n'})
        self.scan()
        self.command('bootstrap')
        method = self.root / 'card.txt'
        card = ['--gap', 'L-meta-102', '--method', 'case-separation', '--source', f'{pin}:{ALPHA}']
        method.write_text('Old approach; preserve for history.')
        old = json.loads(self.command('record', 'Old', method, *card))['note']
        method.write_text('Check the constructor premise before applying the accepted lower bound.')
        current = json.loads(self.command('record', 'New', method, *card,
                                          '--statement-sha', brief.digest(b'True')))['note']
        page = frontier_read.read_page(self.root, 'structure', 'L-meta-102', pin=pin)
        self.assertEqual([row['path'] for row in page['reductions']], [CUT])
        self.assertEqual([(row['id'], row['superseded'], row['freshness']) for row in page['cards']],
                         [(current, False, 'matched'), (old, True, 'matched')])
        self.assertEqual(page['cards'][0]['evidence'][0]['blob'], blobs[ALPHA])
        self.assertEqual(json.loads(self.command('resume'))['proof_cards'], 2)
        self.assertEqual(json.loads(self.command('notes', 'case-separation'))['notes'][0]['card_gap'], 'L-meta-102')

        receipt = self.root / 'operator-only.json'
        posted = {'id': 'L-meta-102', 'module': 'PEqualNP.Outside.L_meta_102',
                  'file': BETA, 'statement': 'True', 'imports': []}
        args = Namespace(receipt=receipt, checkout=self.store, ref=pin, evidence=None, frontier_note=(old, current))
        with patch.object(frontier, 'DEFAULT', self.root):
            receipt.write_text(json.dumps({'lease': {'id': 'fixture-token'}, 'gap': posted}))
            handoff = brief.brief(args)
            self.assertIn(method.read_text(), handoff)
            self.assertNotIn('Old approach', handoff)
            receipt.write_text(json.dumps({'lease': {'id': 'fixture-token'}, 'gap': {**posted, 'statement': 'False'}}))
            self.assertNotIn(method.read_text(), brief.brief(args))

    def test_ordinary_brief_selects_latest_reviewed_compatible_cards_without_operator_ids(self):
        proofs = {ALPHA: b'theorem L_meta_101 : True := by trivial\n'}
        anchor, _ = self.commit(proofs, toolchain=b'fixture:version-a\n')
        self.scan()
        note = self.root / 'auto-card.txt'
        base = ['--source', f'{anchor}:{ALPHA}']
        gap = ['--gap', 'L-meta-102']
        digest = ['--statement-sha', brief.digest(b'True')]

        def record(text, *fields):
            note.write_text(text)
            return json.loads(self.command('record', text, note, *base, *fields))['note']

        record('Superseded card.', *gap, '--method', 'matching-method', *digest)
        good = record('Latest exact card.', *gap, '--method', 'matching-method', *digest)
        record('Mismatch statement card.', *gap, '--method', 'different-statement',
               '--statement-sha', brief.digest(b'False'))
        record('Unbound note.')
        target = {'id': 'L-meta-102', 'module': 'PEqualNP.Outside.L_meta_102',
                  'file': BETA, 'statement': 'True', 'imports': ['PEqualNP.Defs']}
        receipt = self.root / 'fixture-receipt.json'

        def render(*, posted=target, ref=anchor, directory=self.root):
            receipt.write_text(json.dumps({'lease': {'id': 'fixture-token'}, 'gap': posted}))
            args = Namespace(receipt=receipt, checkout=self.store, ref=ref, evidence=None, frontier_note=())
            with patch.object(frontier, 'DEFAULT', directory):
                return brief.brief(args)

        handoff = render()
        self.assertIn(f'Reviewed snapshot: `{anchor}`', handoff)
        self.assertIn(f'### Frontier note {good}', handoff)
        self.assertIn('Latest exact card.', handoff)
        for text in ('Superseded card.', 'Mismatch statement card.', 'Unbound note.'):
            self.assertNotIn(text, handoff)
        self.assertNotIn('Latest exact card.', render(posted={**target, 'kind': 'refute'}))
        changed, _ = self.commit(proofs, toolchain=b'fixture:version-b\n')
        self.assertNotIn('Latest exact card.', render(ref=changed))  # Same proof blob, changed model.
        unavailable = render(directory=self.root / 'missing-frontier')
        self.assertIn('Local reviewed snapshot unavailable', unavailable)
        self.assertIn('## Submission goal', unavailable)

    def test_bootstrap_core_and_incremental_catalog_are_separately_retrievable(self):
        alpha = b'theorem L_meta_101 : True := by trivial\n'
        beta = b'theorem L_meta_102 : True := by trivial\n'
        seed, seed_blobs = self.commit({ALPHA: alpha})
        self.pr_unavailable = True
        self.scan()
        indexed = json.loads(self.command('bootstrap'))
        self.assertEqual(indexed['pin'], seed)
        self.assertEqual(indexed['counts']['declaration'], 1)
        self.command('bootstrap', '--caught-up', exit_code=1)
        note = self.root / 'reviewed.txt'
        note.write_text('A fixture showing a reusable proof method.', encoding='utf-8')
        self.command('record', 'Original method', note, '--core', '--source', f'{seed}:{ALPHA}')
        self.assertEqual(json.loads(self.command('bootstrap', '--caught-up'))['phase'], 'incremental')

        new, new_blobs = self.commit({ALPHA: alpha, BETA: beta})
        self.scan(elapsed=180)
        self.command('record', 'Later elaboration', note, '--source', f'{new}:{BETA}')
        current = json.loads(self.command('catalog', '--limit', 1))
        self.assertEqual(current['pin'], new)
        older = json.loads(self.command('catalog', '--pin', seed))
        self.assertEqual([row['blob'] for row in older['rows']], [seed_blobs[ALPHA]])
        later = json.loads(self.command('catalog', '--pin', new, '--cursor', current['next_after']))
        self.assertEqual([row['blob'] for row in later['rows']], [new_blobs[BETA]])
        changes = json.loads(self.command('commits', 'L-meta-102'))
        self.assertEqual(changes['rows'], [{'commit': new, 'blob': new_blobs[BETA], 'status': 'present'}])
        core = json.loads(self.command('core'))['notes']
        self.assertEqual([row['title'] for row in core], ['Original method'])
        self.assertEqual(core[0]['evidence'][0]['blob'], seed_blobs[ALPHA])
        notes = json.loads(self.command('notes', 'fixture', '--limit', 1))
        self.assertEqual(notes['notes'][0]['title'], 'Later elaboration')
        prior = json.loads(self.command('notes', 'fixture', '--cursor', notes['next_before']))
        self.assertEqual(prior['notes'][0]['title'], 'Original method')

    def test_tracked_head_recurrence_path_move_and_exact_ack(self):
        self.commit({})
        self.command('targets', 'L-meta-101', 'L-meta-102')
        self.set_pr(77, ALPHA, HEAD_A, BLOB_A)
        self.listed = [77]
        first, = self.rows(self.scan(), 'advisory')
        self.assert_identity(first, number=77, path=ALPHA, head=HEAD_A, blob=BLOB_A, state='open')

        self.listed = []  # Direct refresh, not rediscovery from the recent PR list.
        self.set_pr(77, ALPHA, HEAD_B, BLOB_B)
        second, = self.rows(self.scan(), 'advisory')
        self.assert_identity(second, number=77, path=ALPHA, head=HEAD_B, blob=BLOB_B, state='open')
        self.assertLess(first['seq'], second['seq'])

        self.set_pr(77, ALPHA, HEAD_A, BLOB_A)
        third, = self.rows(self.scan(), 'advisory')
        self.assert_identity(third, number=77, path=ALPHA, head=HEAD_A, blob=BLOB_A, state='open')
        self.assertLess(second['seq'], third['seq'])
        self.command('ack', 'retained', first['seq'], exit_code=1)
        with frontier.journal(self.root) as db:
            self.assertEqual(self.rows(frontier.inbox(db, 32), 'advisory'), [third])
        self.command('ack', 'retained', third['seq'])
        self.assertEqual(self.rows(self.scan(), 'advisory'), [])

        self.set_pr(77, BETA, HEAD_B, BLOB_B)
        by_path = {row['path']: row for row in self.rows(self.scan(), 'advisory')}
        self.assertEqual(set(by_path), {ALPHA, BETA})
        self.assert_identity(by_path[ALPHA], number=77, head=HEAD_B, blob=None, state='invalidated')
        self.assert_identity(by_path[BETA], number=77, head=HEAD_B, blob=BLOB_B, state='open')

        # Close and reopen the journal instead of checking the writer's transaction.
        with frontier.journal(self.root) as db:
            page_one = frontier.history(db, '#77', None, 2)
            self.assertIsNotNone(page_one['next_before'])
            page_two = frontier.history(db, '#77', page_one['next_before'], 8)
            alpha_history = frontier.history(db, ALPHA, None, 8)['observations']
        recent = {row['seq']: row for row in page_one['observations']}
        self.assertEqual(set(recent), {row['seq'] for row in by_path.values()})
        self.assertTrue(all(row['current'] for row in recent.values()))
        history = {row['seq']: row for row in page_two['observations']}
        self.assertEqual(set(history), {first['seq'], second['seq'], third['seq']})
        self.assertTrue(all(not row['current'] for row in history.values()))
        self.assert_identity(history[first['seq']], head=HEAD_A, disposition=None)
        self.assert_identity(history[second['seq']], head=HEAD_B)
        self.assert_identity(history[third['seq']], head=HEAD_A, disposition='retained')
        self.assertEqual({row['seq'] for row in alpha_history}, {*history, by_path[ALPHA]['seq']})

        self.set_pr(77, ALPHA, HEAD_A, BLOB_A)
        rebound = {row['path']: row for row in self.rows(self.scan(), 'advisory')}
        self.assertEqual(set(rebound), {ALPHA, BETA})
        self.assert_identity(rebound[ALPHA], head=HEAD_A, blob=BLOB_A, state='open')
        self.assert_identity(rebound[BETA], head=HEAD_A, blob=None, state='invalidated')
        self.assertLess(by_path[ALPHA]['seq'], rebound[ALPHA]['seq'])

    def test_malformed_identity_and_prefix_only_prose_do_not_become_exact(self):
        self.commit({})
        self.command('targets', 'L-meta-101', 'L-meta-102')
        prefix = HEAD_A[:12]
        self.set_pr(77, ALPHA, HEAD_A, BLOB_A)
        self.set_pr(78, BETA, prefix, BLOB_B)  # A directly returned prefix is not a full identity.
        self.prs[77]['comments'] = 1
        self.comments[77] = [{
            'id': 1001, 'user': {'login': 'pequalnp-intake', 'type': 'Bot'},
            'html_url': f'https://github.com/{sources.REPO}/pull/77#issuecomment-1001',
            'created_at': '2026-01-01T00:00:00Z', 'updated_at': '2026-01-01T00:00:00Z',
            'body': f'Checked on the base repository at commit `{prefix}`.\n\n**ACCEPTED**\n{RAW}',
        }]
        self.listed = [77, 78]
        inbox = self.scan()
        self.assertEqual(inbox['advisory']['status'], 'partial')
        row, = self.rows(inbox, 'advisory')
        self.assert_identity(row, number=77, path=ALPHA, head=HEAD_A, blob=BLOB_A,
                             state='open', attribution='unknown')
        self.assertEqual(self.rows(inbox, 'accepted'), [])
        with frontier.journal(self.root) as db:
            self.assertEqual(frontier.history(db, '#78', None, 8)['observations'], [])
        emitted = self.command('inbox')
        self.assertNotIn(RAW, emitted)
        self.assertNotIn('**ACCEPTED**', emitted)
        self.assertNotIn('issuecomment-1001', emitted)


class FrontierLunaTransitions(unittest.TestCase):
    def test_duplicate_prs_share_a_target_and_cannot_turn_a_closure_into_acceptance(self):
        rows = [
            {'kind': 'advisory', 'seq': 11, 'number': 81, 'path': ALPHA, 'state': 'closed', 'head': HEAD_A},
            {'kind': 'advisory', 'seq': 24, 'number': 93, 'path': ALPHA, 'state': 'merged', 'head': HEAD_B},
            {'kind': 'advisory', 'seq': 29, 'number': 97, 'path': BETA, 'state': 'open'},
        ]
        grouped = frontier_prs.group_rows(rows)
        self.assertEqual({k: [row['number'] for row in v] for k, v in grouped.items()},
                         {'L_meta_101': [81, 93], 'L_meta_102': [97]})
        payload = {
            'batch_id': 'b1', 'attempt_id': 'b1', 'target': 'L_meta_101', 'reports': [
                {'observation_id': '11', 'transition': 'merged', 'summary': 'A duplicate closed.'},
                {'observation_id': '24', 'transition': 'merged', 'summary': 'GitHub reported a merge.'},
            ],
        }
        with self.assertRaisesRegex(ValueError, 'changed or duplicated'):
            frontier_prs.validate_reports(payload, 'L_meta_101', 'b1', grouped['L_meta_101'])
        payload['reports'][0]['transition'] = 'closed'
        reports = frontier_prs.validate_reports(payload, 'L_meta_101', 'b1', grouped['L_meta_101'])
        self.assertEqual([(r['number'], r['kind'], r['head'], r['transition']) for r in reports],
                         [(81, 'advisory', HEAD_A, 'closed'), (93, 'advisory', HEAD_B, 'merged')])


class FrontierParentUpdate(unittest.TestCase):
    def test_unattributed_or_mismatched_significant_update_does_not_reach_main(self):
        update = {'headline': 'Stronger bound accepted', 'impact': 'Do not repeat the weaker case.'}
        result = {'batch_id': 'b11', 'attempt_id': 'a11', 'parent_update': update, 'evidence': []}
        routine = {key: value for key, value in result.items() if key != 'parent_update'}
        with redirect_stdout(io.StringIO()) as output:
            frontier_analyze.emit(frontier_analyze.parent_report(routine, 'b11', 'a11'))
        self.assertEqual(output.getvalue(), '')
        with self.assertRaisesRegex(ValueError, 'no cited evidence'):
            frontier_analyze.parent_report(result, 'b11', 'a11')
        result['evidence'] = [{'observation_id': '31', 'channel': 'advisory'}]
        with self.assertRaisesRegex(ValueError, 'wrong batch or attempt'):
            frontier_analyze.parent_report(result, 'b11', 'later-attempt')
        report = frontier_analyze.parent_report(result, 'b11', 'a11')
        assert report is not None
        self.assertEqual(report['evidence'], [{'id': '31', 'channel': 'advisory'}])
        self.assertEqual(report['review'], 'pending')
        with redirect_stdout(io.StringIO()) as output:
            frontier_analyze.emit(report)
        line = output.getvalue()
        self.assertTrue(line.startswith('frontier significant '))
        self.assertEqual(json.loads(line.removeprefix('frontier significant '))['attempt'], 'a11')


if __name__ == '__main__':
    unittest.main()
