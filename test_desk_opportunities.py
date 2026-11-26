from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import desk
import desk_opportunities as opportunities
import frontier


class OperatorNomination(unittest.TestCase):
    def test_exact_accepted_proof_closes_opportunity_before_any_desk_call(self):
        scratch = frontier.WORK / 'verify'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='nomination.', dir=scratch) as directory:
            work = Path(directory).resolve()
            root = work / 'frontier'
            checkout = work / 'proofs'
            checkout.mkdir()

            def git(*args):
                return subprocess.check_output(['git', '-C', str(checkout), *args], text=True, timeout=4).strip()

            git('init', '-q', '--template=')
            authority = work / 'authority.json'
            authority.write_text(json.dumps({'handle': desk.HANDLE, 'not_before': 0, 'retired': [], 'handoff': 'fixture'}))
            authority.chmod(0o600)
            method_path = 'lean/PEqualNP/Outside/L_meta_2.lean'
            target_path = 'lean/PEqualNP/Outside/L_meta_1.lean'
            directory = checkout / method_path
            directory.parent.mkdir(parents=True)
            directory.write_text('theorem witness : True := by trivial\n')

            def advance():
                git('add', 'lean')
                git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
                pin = git('rev-parse', 'HEAD')
                git('update-ref', 'refs/remotes/upstream/main', pin)
                return pin

            first_pin = advance()
            board = work / 'observed.json'
            board.write_text(json.dumps({'open_gaps': 1, 'updated_at': '2026-01-01T12:00:00Z', 'gaps': [
                {'id': 'L-meta-1', 'kind': 'prove', 'level': 'open', 'offerable': True, 'points': 42}]}))
            opportunities.archive.import_board(root, board)
            note = 'Check this first premise.'
            with frontier.journal(root, write=True) as db:
                db.execute('INSERT INTO note(id,title,text,evidence,created) VALUES (?,?,?,?,?)',
                           (1, 'Fixture', note, json.dumps([{'kind': 'accepted', 'tip': first_pin, 'path': method_path,
                                                           'blob': git('rev-parse', f'HEAD:{method_path}')}]), 1))
            version = opportunities.archive.shortlist(root)[0]['version']

            def invoke(*args):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = opportunities.main(args, work=work, clock=lambda: 1_800_000_000)
                return code, json.loads(out.getvalue())

            with patch.object(opportunities.upstream, 'refresh', side_effect=opportunities.upstream.accepted), patch.object(
                    opportunities.upstream, 'terminal_step', return_value=False) as remote:
                code, queued = invoke('nominate', version, '--note', '1', '--premise', note)
                self.assertEqual((code, queued['state']), (0, 'queued'))
                self.assertEqual(remote.call_args.args, ('L-meta-1',))
                remote.reset_mock()
                (checkout / target_path).write_text('theorem target : True := by trivial\n')
                second_pin = advance()
                code, result = invoke('nominate', version, '--note', '1', '--premise', note)
                self.assertEqual((code, result['state'], result['proof_pin']), (3, 'settled', second_pin))
                remote.assert_not_called()
                _, review = invoke('review', 'L-meta-1', '--term', 'Fixture')
                self.assertEqual(review['named_requests'][0]['review']['desk_version'], version)
                self.assertEqual(review['settlement_history'][0]['blob'], git('rev-parse', f'HEAD:{target_path}'))
                _, rank = invoke('rank')
                self.assertEqual(rank['observations'], [])
