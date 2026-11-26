from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import desk
import desk_opportunity_store as archive
import frontier
import opportunity_watch as opportunity


class OpportunityLoop(unittest.TestCase):
    def test_checked_route_requires_an_armed_unfenced_desk_and_nominates_once(self):
        scratch = frontier.WORK / 'verify' / 'opportunity-loop'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='composition.', dir=scratch) as directory:
            work = Path(directory).resolve()
            root = work / 'frontier'
            checkout = work / 'proofs'
            checkout.mkdir()
            root.mkdir()
            now = 1_800_000_000
            env = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}

            def git(*args):
                return subprocess.check_output(['git', '-C', str(checkout), *args], env=env, text=True, timeout=4).strip()

            git('init', '-q', '--template=', '--object-format=sha1')
            target_id = 'L-pcx-120'
            exemplar = 'lean/PEqualNP/Outside/L_pcx_118.lean'
            proposition = ('¬ (∃ π : List (PEqualNP.ProofComplexity.LinClause (Fin 4 × Fin 3)), '
                           'PEqualNP.ProofComplexity.IsLinRefutation (PEqualNP.ProofComplexity.PHP 4 3) π ∧ π.length ≤ 47)')
            candidate_file = checkout / exemplar
            candidate_file.parent.mkdir(parents=True)
            candidate_file.write_text(f'import PEqualNP.Defs\n\ntheorem PEqualNP.Outside.L_pcx_118 : {proposition} := by\n  trivial\n')
            git('add', exemplar)
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
            pin = git('rev-parse', 'HEAD'); blob = git('rev-parse', f'HEAD:{exemplar}')
            git('update-ref', 'refs/remotes/upstream/main', pin)
            store = root / 'main.git'
            subprocess.run(['git', 'clone', '-q', '--bare', '--no-local', str(checkout), str(store)],
                           check=True, env=env, timeout=5)
            # Match the frontier's deliberately minimal trusted bare-store config.
            (store / 'config').write_text('[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = true\n')
            subprocess.run(['git', '--git-dir', str(store), 'update-ref', 'refs/frontier/accepted-main', pin],
                           check=True, env=env, timeout=4)
            with frontier.journal(root, write=True) as journal:
                frontier.put(journal, 'accepted_tip', pin)
            with sqlite3.connect(work / 'brief-declarations.sqlite3') as cache:
                cache.execute('CREATE TABLE declaration_v1(path TEXT PRIMARY KEY,blob BLOB,line INTEGER,signature TEXT)')
                cache.execute('INSERT INTO declaration_v1 VALUES (?,?,?,?)', (exemplar, blob.encode(), 3, proposition))
            authority = work / 'authority.json'
            authority.write_text(json.dumps({'handle': desk.HANDLE, 'not_before': 0, 'retired': [], 'handoff': 'fixture'}))
            authority.chmod(0o600)
            clock = lambda: now
            iso = datetime.fromtimestamp(now, timezone.utc).isoformat()
            board = work / 'board.json'
            board.write_text(json.dumps({'updated_at': iso, 'open_gaps': 1, 'gaps': [
                {'id': target_id, 'kind': 'prove', 'level': 'open', 'points': 950, 'offerable': True}]}))
            first_board = archive.import_board(root, board)
            tied = json.loads(board.read_bytes())
            tied['gaps'][0]['points'] = 800
            board.write_text(json.dumps(tied))
            other_board = archive.import_board(root, board)
            self.assertNotEqual(first_board['board_sha256'], other_board['board_sha256'])
            self.assertEqual(archive.shortlist(root), [])
            capture = {'board_sha256': first_board['board_sha256']}
            target = {'id': target_id, 'file': 'lean/PEqualNP/Outside/L_pcx_120.lean', 'module': 'PEqualNP.Outside.L_pcx_120',
                      'statement': proposition, 'imports': ['PEqualNP.Defs'], 'kind': 'check',
                      'offerable': True, 'observed_at': iso, 'settled': False}
            with patch.object(opportunity.source, 'fetch_target', return_value=target), patch.object(
                    desk.upstream, 'refresh', side_effect=desk.upstream.accepted), patch.object(
                    desk.upstream, 'terminal_step', return_value=False):
                passive = opportunity.triage(work, root, admit=True, clock=clock, **capture)
                self.assertEqual(passive['state'], 'ready-intake-fenced')
                self.assertEqual(desk.named_history(work), [])
                self.assertEqual(desk.main(['arm'], work=work, clock=clock), 0)
                ready = opportunity.triage(work, root, admit=True, clock=clock, **capture)
                self.assertEqual(ready['state'], 'queued')
                self.assertEqual(ready['review'], passive['review'])
                intent, = desk.named_history(work)
                self.assertEqual(intent['review']['target'], desk.target_binding(target))
                self.assertEqual(opportunity.triage(work, root, admit=True, clock=clock, **capture)['state'], 'checked-transfer')
                self.assertEqual(len(desk.named_history(work)), 1)
            reviews = opportunity._inbox(root, 8, target_id)['reviews']
            self.assertEqual(len(reviews), 3)
            recorded = next(r for r in reviews if r['id'] == ready['review'])
            self.assertEqual(recorded['route']['blob'], blob)
            self.assertEqual(recorded['listed_points'], 950)
            self.assertEqual(recorded['intent'], intent['id'])
