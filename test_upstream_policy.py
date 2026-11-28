from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import frontier
import upstream_policy as policy


class PolicyVersions(unittest.TestCase):
    def test_policy_snapshot_uses_the_trusted_proof_checkout_without_a_frontier_collector(self):
        with tempfile.TemporaryDirectory(prefix='policy-git.') as directory:
            work = Path(directory).resolve()
            repo = work / 'proofs'
            repo.mkdir()

            def git(*args, data=None):
                return subprocess.check_output(['git', '-C', repo, *args], input=data).strip()

            body = b'Keep the lease through submission.\n'
            git('init', '-q', '--object-format=sha1', '--template=')
            blob = git('hash-object', '-w', '--stdin', data=body)
            helper_path = 'tools/check-lean-memory.mjs'
            helper_body = b'export const oomEvent = "oom_kill";\n'
            helper_blob = git('hash-object', '-w', '--stdin', data=helper_body)
            tools = git('mktree', data=b'100644 blob ' + helper_blob + b'\tcheck-lean-memory.mjs\n')
            tree = git('mktree', data=b'100644 blob ' + blob + b'\tCONTRIBUTING.md\n'
                       b'040000 tree ' + tools + b'\ttools\n')
            pin = git('-c', 'user.name=Policy Fixture', '-c', 'user.email=fixture@example.invalid',
                      'commit-tree', tree.decode(), '-m', 'Accepted rules').decode()
            git('update-ref', 'refs/remotes/upstream/main', pin)
            (repo / 'CONTRIBUTING.md').write_text('Untrusted working copy.')
            self.assertEqual(policy._git_snapshot(work / 'frontier'), (pin, {
                'git:CONTRIBUTING.md': (f'{pin}:CONTRIBUTING.md', body),
                'git:' + helper_path: (f'{pin}:{helper_path}', helper_body),
            }))

    def test_changes_and_removals_survive_unavailable_sources_and_review(self):
        scratch = frontier.WORK / 'verify'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='policy-test.', dir=scratch) as directory:
            root = Path(directory).resolve()
            now = 1_800_000_000
            initial = b'JOIN THE ATTACK\nTake a lease before proving.\n'
            changed = b'JOIN THE ATTACK\nRenew the lease just before submitting.\n'
            helper = 'git:tools/pnp.sh'
            workflow = 'git:.github/workflows/verify.yml'
            memory = 'git:tools/check-lean-memory.mjs'
            pa, pb = 'a' * 40, 'b' * 40
            git_first = (pa, {helper: (pa + ':tools/pnp.sh', b'echo take a lease'),
                              workflow: (pa + ':.github/workflows/verify.yml', b'    timeout-minutes: 12\n'),
                              memory: (pa + ':tools/check-lean-memory.mjs', b'export const mode = 1;\n')})
            git_next = (pb, {workflow: (pb + ':.github/workflows/verify.yml', b'    timeout-minutes: 15\n'),
                             memory: (pb + ':tools/check-lean-memory.mjs', b'export const mode = 2;\n')})

            def scan(join, git):
                with (patch.object(policy, '_site_bytes', side_effect=OSError('offline')) if join is None
                      else patch.object(policy, '_site_bytes', return_value=join)), patch.object(
                        policy, '_website_desk', side_effect=OSError('offline')), patch.object(
                        policy, '_git_snapshot', return_value=git):
                    return policy.scan(root, clock=lambda: now)

            def cli(*args, code=0):
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    if code:
                        with self.assertRaises(SystemExit) as cm:
                            policy.main(args, root=root, clock=lambda: now)
                        self.assertEqual(cm.exception.code, code)
                    else:
                        self.assertEqual(policy.main(args, root=root, clock=lambda: now), 0)
                return out.getvalue()

            first = {row['source']: row['id'] for row in scan(initial, git_first)}
            self.assertEqual(scan(initial, git_first), [])
            now += 60
            self.assertEqual(scan(None, git_first), [])
            now += 60
            changes = {row['source']: row for row in scan(changed, git_next)}
            self.assertEqual(changes[helper]['change'], 'removed')
            self.assertEqual(changes[workflow]['change'], 'changed')
            self.assertIn('checker/resources', changes[workflow]['categories'])
            self.assertIn('checker/resources', changes[memory]['categories'])
            self.assertIn('+export const mode = 2;', cli('diff', str(changes[memory]['id'])))
            self.assertIn('admission/leases', changes['website:join']['categories'])
            self.assertIn('publication/credit', changes['website:join']['categories'])
            self.assertIn('-echo take a lease', cli('diff', str(changes[helper]['id'])))
            self.assertIn('+Renew the lease', cli('diff', str(changes['website:join']['id'])))
            initial_id = str(first['website:join'])
            cli('review', initial_id, 'baseline', 'Reviewed initial join instructions')
            cli('review', initial_id, 'adopted', 'Cannot overwrite an earlier review', code=2)
            now += 60
            reverted, = scan(initial, git_next)
            self.assertNotEqual(reverted['id'], first['website:join'])
            pending = json.loads(cli('inbox'))
            self.assertNotIn(first['website:join'], [row['id'] for row in pending['items']])
            self.assertIn(reverted['id'], [row['id'] for row in pending['items']])
            full = json.loads(cli('inbox', '--all'))
            self.assertEqual(next(row for row in full['items'] if row['id'] == reverted['id'])['previous'],
                             changes['website:join']['id'])
            self.assertEqual(next(s for s in full['sources'] if s['source'] == 'website:desk-ui')['state'], 'unavailable')
