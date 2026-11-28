"""Replay the public frontier offline through the production Git and journal readers."""
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import brief
import desk
import frontier
import frontier_grants
import frontier_read
import lifecycle
import native_dispatch
import proof_hints
from frontier_catalog import ACCEPTED_REF, build as build_catalog


OUTSIDE = 'lean/PEqualNP/Outside/'
ALPHA = OUTSIDE + 'L_meta_101.lean'
BETA = OUTSIDE + 'L_meta_102.lean'
CUT = OUTSIDE + 'R_meta_102_1.lean'
RESEARCH = 'notes/note-1-proof-method.md'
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

    def git(self, *args, data=b''):
        env = dict(PATH=os.environ.get('PATH', os.defpath), HOME='/dev/null', LC_ALL='C',
                   GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null', GIT_ALLOW_PROTOCOL='',
                   GIT_AUTHOR_NAME='Frontier Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                   GIT_COMMITTER_NAME='Frontier Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')
        return subprocess.run(['git', '--git-dir', str(self.store), *args], input=data,
                              capture_output=True, check=True, env=env, timeout=10).stdout.decode().strip()

    def commit(self, proofs, *, toolchain=None):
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
        self.tip = self.git('commit-tree', tree, *parents, '-m', 'Fixture main')
        self.git('update-ref', 'refs/heads/main', self.tip)
        return self.tip, blobs

    def archive_tip(self):
        self.git('update-ref', ACCEPTED_REF, self.tip)
        with frontier.journal(self.root, write=True) as db:
            frontier.put(db, 'accepted_tip', self.tip)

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

    def test_only_sol_lookup_can_read_prepared_grant_fields(self):
        pin, _ = self.commit({ALPHA: b'theorem L_meta_101 : True := by trivial\n'})
        with frontier.journal(self.root, write=True):
            pass
        token = 'private-test-receipt-token'
        posted = {'id': 'L-meta-101', 'module': 'PEqualNP.Outside.L_meta_101', 'file': ALPHA,
                  'kind': 'refute', 'statement': '∀ n : Nat, n = n', 'imports': ['PEqualNP.Defs'],
                  'level': 'hard', 'lease': token, 'sketch': RAW, 'search_assignment': {'shard': 9}}
        self.assertTrue(frontier_grants.publish(self.root, posted, pin, token))
        page = frontier_read.read_grant(self.root, posted['id'])
        self.assertEqual(set(page), {'grant'})
        projection = page['grant']
        self.assertEqual((projection['kind'], projection['statement'], projection['proof_pin']),
                         ('refute', posted['statement'], pin))
        self.assertEqual(projection['source'], 'prepared-posted-target-not-lease-status')
        self.assertNotIn(token, json.dumps(projection))
        self.assertNotIn(RAW, json.dumps(projection))
        self.assertFalse(set(projection) & {'lease', 'sketch', 'search_assignment', 'receipt', 'expiry'})
        self.assertEqual(frontier_read.read_page(self.root, 'prepared-grant', posted['id'])['reason'], 'invalid')
        self.assertEqual(frontier_read.read_grant(self.root, '../operator-only')['state'], 'unavailable')
        self.assertFalse(frontier_grants.publish(self.root, {**posted, 'statement': 'True -- ' + token}, pin, token))

    def test_cold_status_and_worker_lookup_do_not_need_a_model_session(self):
        pin, blobs = self.commit({ALPHA: b'theorem L_meta_101 : True := by trivial\n'})
        self.archive_tip()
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

        # Existing push data is historical and is neither replayed nor deleted.
        cli = ['python3', str(frontier.WORK.parent / 'frontier.py'), '--state-dir', str(self.root)]
        raw_status = subprocess.check_output(cli + ['status'], text=True)
        status = json.loads(raw_status)
        self.assertEqual(status['bootstrap']['pin'], pin)
        self.assertEqual(status['state'], 'archived')
        self.assertNotIn(report['headline'], raw_status)
        self.assertEqual(json.loads(update.read_text()), report)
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
                         frontier_note=(result['note'],))
        with patch.object(frontier, 'DEFAULT', self.root):
            handoff = brief.brief(args)
            self.assertIn(method.read_text(), handoff)
            self.assertIn(blobs[ALPHA], handoff)
            self.assertNotIn(token, handoff)
            args.ref, _ = self.commit({ALPHA: b'theorem L_meta_101 : True := True.intro\n'})
            stale = brief.brief(args)
        self.assertNotIn(method.read_text(), stale)
        self.assertIn('source missing or changed at this proof pin', stale)

    def test_card_handoff_checks_exact_statement_and_current_revision(self):
        alpha = b'theorem L_meta_101 : True := by trivial\n'
        pin, blobs = self.commit({ALPHA: alpha, CUT: b'-- accepted reduction\n'})
        self.archive_tip()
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
        self.assertEqual(json.loads(self.command('status'))['proof_cards'], 2)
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
        self.archive_tip()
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

    def test_exact_hint_targets_live_receipt_and_skips_cards_in_brief(self):
        pin, _ = self.commit({ALPHA: b'theorem L_meta_101 : True := by trivial\n'})
        self.archive_tip()
        work = self.root / 'work'
        run = work / 'runs/exact'
        (run / 'scratch').mkdir(parents=True, mode=0o700)
        (work / 'proofs').symlink_to(self.store, target_is_directory=True)
        (work / 'frontier').symlink_to(self.root, target_is_directory=True)
        gap = 'L-meta-102'
        secret = '10000000-0000-0000-0000-000000000002'
        session = '10000000-0000-0000-0000-000000000001'
        now = 1_700_000_000
        auth = dict(handle=desk.HANDLE, retired=[], handoff='offline hint fixture', not_before=0)
        auth_file = work / 'authority.json'
        auth_file.write_text(json.dumps(auth))
        auth_file.chmod(0o600)
        receipt = dict(gap=dict(id=gap, module='PEqualNP.Outside.L_meta_102', file=BETA,
                                statement='True', imports=[]),
                       lease=dict(id=secret, expires_at=datetime.fromtimestamp(now + 600, timezone.utc).isoformat()))
        with desk.writer(work) as db, db:
            desk.apply_reply(db, {'action': 'next'}, desk.Reply(200, None, json.dumps(receipt).encode()), now, auth, now)
            db.execute('UPDATE intake SET armed=1')
        cap = lifecycle.issue(work, gap, secret, run, pin, now)
        args = ['--gap', gap, '--source', f'{pin}:{ALPHA}']
        note_file = self.root / 'live-card.txt'

        def card(text, method, statement='True'):
            note_file.write_text(text)
            return json.loads(self.command('record', text, note_file, *args, '--method', method,
                                           '--statement-sha', brief.digest(statement.encode())))['note']

        receipt_file = self.root / 'test-receipt.json'
        receipt_file.write_text(json.dumps(receipt))
        old = card('Old but already briefed.', 'early-method')
        with patch.object(frontier, 'DEFAULT', self.root):
            handoff = brief.brief(Namespace(receipt=receipt_file, checkout=self.store, ref=pin,
                                             evidence=None, frontier_note=()))
        self.assertIn(f'### Frontier note {old}', handoff)
        (run / 'brief.md').write_text(handoff)
        card('Same gap but wrong statement.', 'wrong-statement', 'False')
        late = card('New checked transport premise.', 'late-method')
        def collect(owner=session):
            return proof_hints.collect(work, owner, clock=lambda: now)

        with desk._local_writer(work) as db:
            reserved = native_dispatch._reserve(db, work, str(run), pin, session, now, None)
            claim = native_dispatch._claim(db, str(run), reserved['attempt'], session)
            native_dispatch._begin(db, work, claim, now, None, 'a' * 64)
        self.assertEqual(collect(), [])
        with desk._local_writer(work) as db:
            claim = native_dispatch._claim(db, str(run), reserved['attempt'], session)
            native_dispatch._record(db, work, claim, 'proof-job-102', 'proof-agent-102', now, None)
        with desk._journal(work / 'desk') as writer:
            writer.execute('BEGIN EXCLUSIVE')
            with patch.object(proof_hints.time, 'sleep', side_effect=lambda _: writer.rollback()):
                [result] = collect()
        self.assertEqual((result['run'], result['job'], result['agent']),
                         (str(run), 'proof-job-102', 'proof-agent-102'))
        [hint] = result['hints']
        self.assertEqual(hint['note'], str(late))
        self.assertIn('New checked transport premise.', hint['body'])
        self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(collect('another-session'), [])
        lifecycle.finish(work, cap, 'missing_lemma', 'fixture disposition', now)
        self.assertEqual(collect(), [])

    def test_core_and_separately_archived_catalog_pins_are_retrievable(self):
        alpha = b'theorem L_meta_101 : True := by trivial\n'
        beta = b'theorem L_meta_102 : True := by trivial\n'
        seed, seed_blobs = self.commit({ALPHA: alpha})
        self.archive_tip()
        indexed = json.loads(self.command('bootstrap'))
        self.assertEqual(indexed['pin'], seed)
        self.assertEqual(indexed['counts']['declaration'], 1)
        self.command('bootstrap', '--caught-up', exit_code=1)
        note = self.root / 'reviewed.txt'
        note.write_text('A fixture showing a reusable proof method.', encoding='utf-8')
        self.command('record', 'Original method', note, '--core', '--source', f'{seed}:{ALPHA}')
        self.assertEqual(json.loads(self.command('bootstrap', '--caught-up'))['phase'], 'incremental')

        new, new_blobs = self.commit({ALPHA: alpha, BETA: beta})
        self.archive_tip()
        indexed = build_catalog(self.root, new)
        with frontier.journal(self.root, write=True) as db:
            frontier.put(db, 'catalog_source', indexed)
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

    def test_archived_pr_revisions_and_review_remain_retrievable(self):
        entries = [
            ('advisory', '77:' + ALPHA, ALPHA, {'number': 77, 'state': 'open', 'head': 'a' * 40}, 0),
            ('advisory', '77:' + ALPHA, ALPHA, {'number': 77, 'state': 'closed', 'head': 'b' * 40}, 1),
            ('accepted', RESEARCH, RESEARCH, {'path': RESEARCH, 'change': 'present'}, 1),
            ('hub', 'map', 'map', {'resource': 'map', 'ref': 'data/map/archive.json'}, 1),
        ]
        with frontier.journal(self.root, write=True) as db:
            db.executemany('INSERT INTO item(kind,item_key,path,data,current,observed) VALUES (?,?,?,?,?,1)',
                           [(k, key, path, json.dumps(data), current) for k, key, path, data, current in entries])
        page = json.loads(self.command('history', '#77', '--limit', 1))
        self.assertEqual([row['head'] for row in page['observations']], ['b' * 40])
        prior = json.loads(self.command('history', '#77', '--cursor', page['next_before']))
        self.assertEqual([row['head'] for row in prior['observations']], ['a' * 40])
        self.command('ack', 'retained', 1, exit_code=1)
        self.command('ack', 'retained', 2)
        retained = json.loads(self.command('history', '#77'))['observations'][0]
        self.assertEqual(retained['disposition'], 'retained')
        self.assertEqual(json.loads(self.command('research', RESEARCH))['observations'][0]['path'], RESEARCH)
        self.assertEqual(json.loads(self.command('hub', 'map'))['observations'][0]['ref'], 'data/map/archive.json')


if __name__ == '__main__':
    unittest.main()
