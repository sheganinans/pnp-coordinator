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
            tree = git('mktree', data=b'100644 blob ' + blob + b'\tCONTRIBUTING.md\n')
            pin = git('-c', 'user.name=Policy Fixture', '-c', 'user.email=fixture@example.invalid',
                      'commit-tree', tree.decode(), '-m', 'Accepted rules').decode()
            git('update-ref', 'refs/remotes/upstream/main', pin)
            (repo / 'CONTRIBUTING.md').write_text('Untrusted working copy.')
            self.assertEqual(policy._git_snapshot(work / 'frontier'),
                             (pin, {'git:CONTRIBUTING.md': (f'{pin}:CONTRIBUTING.md', body)}))

            script = b'#!/bin/sh\necho renew the lease\n'
            script_blob = git('hash-object', '-w', '--stdin', data=script)
            tools = git('mktree', data=b'100755 blob ' + script_blob + b'\tpnp.sh\n')
            tree = git('mktree', data=b'100644 blob ' + blob + b'\tCONTRIBUTING.md\n040000 tree ' + tools + b'\ttools\n')
            pin = git('-c', 'user.name=Policy Fixture', '-c', 'user.email=fixture@example.invalid',
                      'commit-tree', tree.decode(), '-p', pin, '-m', 'Add operator CLI').decode()
            git('update-ref', 'refs/remotes/upstream/main', pin)
            self.assertEqual(policy._git_snapshot(work / 'frontier'), (pin, {
                'git:CONTRIBUTING.md': (f'{pin}:CONTRIBUTING.md', body),
                'git:tools/pnp.sh': (f'{pin}:tools/pnp.sh', script),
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
            pa, pb = 'a' * 40, 'b' * 40
            git_first = (pa, {helper: (pa + ':tools/pnp.sh', b'echo take a lease')})
            git_next = (pb, {workflow: (pb + ':.github/workflows/verify.yml', b'name: Verify')})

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
            self.assertEqual(changes[workflow]['change'], 'added')
            self.assertIn('admission/leases', changes['website:join']['categories'])
            self.assertIn('publication/credit', changes['website:join']['categories'])
            self.assertIn('-echo take a lease', cli('diff', str(changes[helper]['id'])))
            self.assertIn('+Renew the lease', cli('diff', str(changes['website:join']['id'])))
            initial_id = str(first['website:join'])
            cli('review', initial_id, 'baseline', 'Reviewed initial join instructions')
            cli('review', initial_id, 'adopted', 'Cannot overwrite an earlier review', code=2)
            # Legacy journals lacked event labels. Attach read-only before the
            # next scan adds the column, while retaining existing decisions.
            with frontier.journal(root, write=True) as db:
                db.execute('ALTER TABLE policy_version DROP COLUMN event')
            expected = sorted(changes.values(), key=lambda change: change['id'])
            self.assertEqual(json.loads(cli('alerts')), expected)
            with frontier.journal(root) as db:
                self.assertNotIn('event', [row['name'] for row in db.execute('PRAGMA table_info(policy_version)')])
            now += 60
            reverted, = scan(initial, git_next)
            self.assertNotEqual(reverted['id'], first['website:join'])
            self.assertEqual(json.loads(cli('alerts')), expected + [reverted])
            pending = json.loads(cli('inbox'))
            self.assertNotIn(first['website:join'], [row['id'] for row in pending['items']])
            self.assertIn(reverted['id'], [row['id'] for row in pending['items']])
            full = json.loads(cli('inbox', '--all'))
            self.assertEqual(next(row for row in full['items'] if row['id'] == reverted['id'])['previous'],
                             changes['website:join']['id'])
            self.assertEqual(next(s for s in full['sources'] if s['source'] == 'website:desk-ui')['state'], 'unavailable')

    def test_watch_replays_exact_pending_alerts_and_throttles_source_transitions(self):
        with tempfile.TemporaryDirectory(prefix='policy-watch.') as directory:
            root = Path(directory).resolve() / 'frontier'
            clock = lambda: 1_800_000_000
            join = b'JOIN THE ATTACK\n'
            helper = 'git:tools/pnp.sh'
            pa, pb, pc = 'a' * 40, 'b' * 40, 'c' * 40
            addition = (pb, {helper: (pb + ':tools/pnp.sh', b'echo renew the lease\n')})
            updated = (pc, {helper: (pc + ':tools/pnp.sh', b'echo release the lease\n')})
            ready = 'upstream policy ready'
            review = 'upstream policy review '
            source = 'upstream policy source '

            def cli(*args):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(policy.main(args, root=root, clock=clock), 0)
                return out.getvalue()

            def watch():
                out = io.StringIO()
                with redirect_stdout(out), patch.object(policy.time, 'sleep', side_effect=[None, KeyboardInterrupt]):
                    with self.assertRaises(KeyboardInterrupt):
                        policy.main(('watch',), root=root, clock=clock)
                return out.getvalue().splitlines()

            self.assertEqual(json.loads(cli('alerts')), [])
            self.assertFalse(root.exists())
            with patch.object(policy, '_site_bytes', return_value=join) as website, patch.object(
                    policy, '_website_desk', return_value=('desk-a', b'baseline frontend')) as desk, patch.object(
                    policy, '_git_snapshot', return_value=(pa, {})) as git:
                policy.scan(root, clock=clock)
                self.assertEqual(json.loads(cli('alerts')), [])
                website.return_value = join + b'Keep the lease.\n'
                desk.return_value = ('desk-b', b'advisory frontend change')
                git.return_value = addition
                changes = {row['source']: row for row in policy.scan(root, clock=clock)}
                first = changes[helper]
                self.assertEqual(first['change'], 'added')
                cli('review', str(changes['website:join']['id']), 'no-action', 'Reviewed join change')
                self.assertEqual(json.loads(cli('alerts')), [first])

                git.side_effect = OSError('fixture unavailable')
                self.assertEqual(watch(), [
                    ready, review + frontier.encode([first]),
                    source + frontier.encode({'source': 'git', 'state': 'unavailable'}),
                ])
                git.side_effect = [OSError('still unavailable'), updated]
                output = watch()
                first_seen, second = json.loads(cli('alerts'))
                self.assertEqual(first_seen, first)
                self.assertGreater(second['id'], first['id'])
                self.assertEqual(second['change'], 'changed')
                self.assertEqual(output, [
                    ready, review + frontier.encode([first]), review + frontier.encode([second]),
                    source + frontier.encode({'source': 'git', 'state': 'current'}),
                ])
                git.side_effect = None
                git.return_value = updated
                first_line = review + frontier.encode([first])
                second_line = review + frontier.encode([second])
                with patch.object(policy, '_REVIEW_LINE', max(len(first_line), len(second_line)) + 1):
                    self.assertEqual(watch(), [ready, first_line, second_line])
                cli('review', str(first['id']), 'adopted', 'Reviewed CLI addition')
                cli('review', str(second['id']), 'no-action', 'Reviewed CLI update')
                self.assertEqual(watch(), [ready])
                self.assertEqual(json.loads(cli('alerts')), [])
