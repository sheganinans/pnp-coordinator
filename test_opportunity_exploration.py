from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import desk
import desk_opportunity_store as archive
import frontier
import frontier_catalog
import opportunity_explore as journal
import opportunity_watch as watcher


class OpportunityMethodQuestions(unittest.TestCase):
    def test_failed_attempt_reopens_on_reviewed_evidence_not_price_churn(self):
        folder = frontier.WORK / 'verify' / 'opportunity-exploration'
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            work = Path(tmp).resolve()
            root = work / 'frontier'
            proof = work / 'proofs'
            proof.mkdir()

            def git(*args):
                return subprocess.check_output(['git', '-C', proof, *args], text=True, timeout=4).strip()

            git('init', '-q', '--template=', '--object-format=sha1')
            gap, donor = 'L-meta-3002', 'L-meta-3001'
            path = frontier.proof_path(donor)
            (proof / path).parent.mkdir(parents=True)
            (proof / path).write_text(
                'import Mathlib\n\ntheorem PEqualNP.Outside.L_meta_3001 : '
                '∀ s : Finset Nat, s.card + 0 = s.card := by simp\n')
            git('add', path)
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
            pin = git('rev-parse', 'HEAD')
            git('update-ref', 'refs/remotes/upstream/main', pin)
            root.mkdir()
            store = root / 'main.git'
            git('clone', '--quiet', '--bare', '--no-local', '.', str(store))
            (store / 'config').write_text('[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = true\n')
            subprocess.run(['git', '--git-dir', store, 'update-ref', 'refs/frontier/accepted-main', pin],
                           check=True, timeout=4)
            catalog = frontier_catalog.build(root, pin)
            with frontier.journal(root, write=True) as db:
                frontier.put(db, 'accepted_tip', pin)
                frontier.put(db, 'catalog_source', catalog)
            now = 1_800_000_000
            iso = datetime.fromtimestamp(now, timezone.utc).isoformat()
            target = {'id': gap, 'file': frontier.proof_path(gap), 'statement': '∀ s : Finset Nat, s.card ≤ s.card',
                      'imports': ['Mathlib'], 'kind': 'check', 'settled': False, 'offerable': True,
                      'version': 'f' * 64, 'observed_at': iso}

            def capture(points):
                raw = json.dumps({'updated_at': iso, 'open_gaps': 1, 'gaps': [
                    {'id': gap, 'kind': 'prove', 'level': 'open', 'points': points, 'offerable': True}]}).encode()
                return archive.import_board_bytes(root, raw)['board_sha256']

            board = capture(1000)
            with patch.object(watcher.source, 'fetch_target', return_value=target):
                first = watcher.triage(work, root, admit=False, clock=lambda: now, board_sha256=board, explore=True)
                self.assertTrue(first['method_queued'])
                a = journal.claim(root, 'main')
                self.assertIn('do not produce the target proof', a['capsule'])
                self.assertEqual(json.loads(a['capsule'])['accepted_shapes'][0]['path'], path)
                journal.record(root, 'main', a['id'], 'job-1', 'Explore1')
                journal.settle(root, 'main', a['id'], 'job-1', 'completed',
                               {'disposition': 'no-route', 'finding': 'No useful comparison without a common bound.',
                                'first_check': 'None for this evidence.', 'limits': 'The target remains open.'})
                board = capture(1100)
                later = watcher.triage(work, root, admit=False, clock=lambda: now, board_sha256=board, explore=True)
                self.assertNotIn('method_queued', later)
            prior = watcher._revisit(work, root, board, None, clock=lambda: now)
            self.assertEqual(journal.claim(root, 'main'), {'state': 'idle'})

            method = root / 'review.txt'
            method.write_text('The target has identical cardinalities on both sides. Check reflexivity under the posted binder.')
            digest = desk.target_binding(target)['statement_sha256']
            with frontier.journal(root, write=True) as db:
                note = frontier.record(db, root, 'Reviewed comparison', method, [], [f'{pin}:{path}'])
                frontier.link_card(db, note, gap, 'cardinality-comparison', digest)
            watcher._revisit(work, root, board, prior, clock=lambda: now)
            b = journal.claim(root, 'main')
            self.assertNotEqual(a['id'], b['id'])
            self.assertEqual(json.loads(b['capsule'])['reviewed_method']['note'], note)
            self.assertEqual(json.loads(b['capsule'])['previous_assessment']['outcome'], 'no-route')
            self.assertEqual(journal.inbox(root)['items'][1]['report']['disposition'], 'no-route')
            self.assertEqual(desk.named_history(work), [])
