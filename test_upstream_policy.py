from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import frontier
import upstream_policy as policy


class PolicyVersions(unittest.TestCase):
    def test_verifier_advisory_uses_warmed_pin_and_publication_paths(self):
        with tempfile.TemporaryDirectory(prefix='policy-verifier.') as directory:
            coordinator = Path(directory).resolve()
            work = coordinator / '.workdir'
            root = work / 'frontier'
            repo = work / 'proofs'
            repo.mkdir(parents=True)
            script = coordinator / 'proof.sh'
            shutil.copyfile(Path(policy.__file__).with_name('proof.sh'), script)

            def git(*args):
                return subprocess.check_output(['git', '-C', repo, *args], stderr=subprocess.DEVNULL).strip().decode()

            def put(path, content):
                target = repo / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)

            def commit():
                git('add', '-A')
                git('-c', 'user.name=Policy Fixture', '-c', 'user.email=fixture@example.invalid',
                    '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture')
                pin = git('rev-parse', 'HEAD')
                git('update-ref', 'refs/remotes/upstream/main', pin)
                return pin

            def verifier(*args, check=True):
                return subprocess.run(['bash', script, *args], capture_output=True, check=check)

            def scan():
                with (patch.object(policy, '_site_bytes', side_effect=OSError('offline')),
                      patch.object(policy, '_website_desk', side_effect=OSError('offline'))):
                    return [change for change in policy.scan(root) if change['source'] == policy._VERIFIER_SOURCE]

            git('init', '-q', '--object-format=sha1', '--template=')
            put('.gitignore', '/lean/.lake/\n')
            put('tools/build.sh', '#!/bin/sh\ntest ! -e ../../fail-warm\n')
            (repo / 'tools/build.sh').chmod(0o755)
            runtime = work / 'runtime'
            for filename in ('lean-toolchain', 'lake-manifest.json'):
                put(f'lean/{filename}', 'same pin\n')
                runtime.mkdir(exist_ok=True)
                (runtime / filename).write_text('same pin\n')
            lake = runtime / 'elan/bin/lake'
            lake.parent.mkdir(parents=True)
            lake.touch(mode=0o700)
            mathlib = runtime / 'packages/mathlib/.lake/build/lib/lean/Mathlib.olean'
            mathlib.parent.mkdir(parents=True)
            mathlib.touch()
            warmed = commit()
            self.assertIsNone(policy._verifier_drift(root, warmed))  # HEAD alone is not a warm receipt.
            verifier('verifier', warmed)

            put('lean/PEqualNP/Outside/Unrelated.lean', 'an accepted proof\n')
            outside = commit()
            git('checkout', '--detach', warmed)
            self.assertEqual(scan(), [])
            verifier('compatible', warmed, outside)

            git('checkout', '--detach', outside)
            helper = 'lean/PEqualNP/Library/Helpers/New.lean'
            put(helper, 'an accepted helper\n')
            library = commit()
            put(helper, 'a further upstream edit\n')
            later = commit()
            git('checkout', '--detach', warmed)
            git('update-ref', 'refs/remotes/upstream/main', library)
            first, = scan()
            self.assertIn(library, first['origin'])
            self.assertIn(warmed, first['origin'])
            self.assertNotEqual(verifier('compatible', warmed, library, check=False).returncode, 0)
            with frontier.journal(root) as db:
                body = db.execute('SELECT body FROM policy_version WHERE id=?', (first['id'],)).fetchone()[0]
            self.assertIn(helper.encode(), body)
            self.assertNotIn(b'Outside', body)
            self.assertEqual(scan(), [])

            unknown = 'a' * 40
            self.assertIsNone(policy._verifier_drift(root, unknown))
            git('update-ref', 'refs/remotes/upstream/main', later)
            self.assertEqual(scan(), [])  # Neither an unknown object nor evolving drift resets it.

            (work / 'fail-warm').touch()
            self.assertNotEqual(verifier('verifier', warmed, check=False).returncode, 0)
            self.assertIsNone(policy._verifier_drift(root, later))
            self.assertEqual(scan(), [])
            (work / 'fail-warm').unlink()
            verifier('verifier', warmed)
            self.assertEqual(scan(), [])  # Unavailable observation was not a compatibility reset.

            git('update-ref', 'refs/remotes/upstream/main', outside)
            self.assertEqual(scan(), [])
            git('update-ref', 'refs/remotes/upstream/main', library)
            reset, = scan()
            self.assertNotEqual(reset['id'], first['id'])

            git('update-ref', 'refs/remotes/upstream/main', later)
            verifier('verifier', library)
            advanced, = scan()
            self.assertIn(library, advanced['origin'])
            self.assertNotEqual(advanced['id'], reset['id'])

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
