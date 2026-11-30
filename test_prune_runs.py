from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import desk
import lifecycle
import prune_runs


class PruneRuns(unittest.TestCase):
    def test_only_old_closed_clean_unused_tree_is_removed(self):
        fixtures = desk.WORK / 'verify'
        fixtures.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='run-prune-test.', dir=fixtures) as tmp:
            work = Path(tmp)
            base = work / 'proofs'
            base.mkdir()

            def git(*args):
                return subprocess.check_output(['git', '-C', base, *args], stderr=subprocess.PIPE).strip().decode()

            git('init', '-q', '--template=')
            (base / '.gitignore').write_text('/lean/.lake/\n')
            git('add', '.gitignore')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net', 'commit', '-qm', 'accepted')
            pin = git('rev-parse', 'HEAD')
            git('update-ref', 'refs/remotes/upstream/main', pin)
            now = 12_000
            (work / 'runs').mkdir()
            runs = {}
            with desk.writer(work) as db, db:
                db.execute(lifecycle.SCHEMA)
                for n, name in enumerate(('eligible', 'active', 'dirty', 'fresh', 'in-use', 'ignored'), 1):
                    run = work / 'runs' / name
                    run.mkdir()
                    runs[name] = run
                    (run / 'work.md').write_text('prior results\n')
                    (run / 'brief.md').write_text('original statement\n')
                    (run / 'scratch').mkdir()
                    (run / 'scratch/replay.log').write_text('evidence\n')
                    git('worktree', 'add', '--quiet', '--detach', str(run / 'tree'), pin)
                    token, gap = str(n), f'L-meta-{n}'
                    closed = None if name == 'active' else 'other'
                    db.execute('INSERT INTO lease(id,gap,receipt,expiry,closed) VALUES(?,?,?,?,?)',
                               (token, gap, b'{}', now + 1000, closed))
                    db.execute('INSERT INTO lead_job(lease,cap_hash,run,base,phase) VALUES(?,?,?,?,?)',
                               (token, bytes([n]), str(run), pin, 'working' if closed is None else 'release'))
                    if closed:
                        released = now - (10 if name == 'fresh' else prune_runs.RETENTION + 1)
                        db.execute("""INSERT INTO request(id,action,gap,lease,sent,floor,received,outcome)
                                   VALUES(?,'release',?,?,?,?,?,'released')""",
                                   (token, gap, token, released - 1, 0, released))
            (runs['dirty'] / 'tree/user-notes.txt').write_text('do not delete\n')
            for name in ('eligible', 'ignored'):
                (runs[name] / 'tree/lean/.lake').mkdir(parents=True)
            (runs['eligible'] / 'tree/lean/.lake/build').mkdir()
            (runs['ignored'] / 'tree/lean/.lake/manual-backup').write_text('keep\n')
            process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                       cwd=runs['in-use'] / 'tree')
            try:
                self.assertEqual(prune_runs.sweep(work, now=now), 1)
                self.assertTrue((runs['eligible'] / 'tree').is_dir())
                self.assertEqual(prune_runs.sweep(work, apply=True, now=now), 1)
                self.assertFalse((runs['eligible'] / 'tree').exists())
                for name, run in runs.items():
                    self.assertEqual((run / 'scratch/replay.log').read_text(), 'evidence\n')
                    self.assertEqual((run / 'work.md').read_text(), 'prior results\n')
                    if name != 'eligible':
                        self.assertTrue((run / 'tree').is_dir(), name)
                self.assertEqual(git('rev-parse', 'upstream/main'), pin)
            finally:
                process.terminate()
                process.wait(timeout=5)


    def test_disposed_checker_tree_drops_only_materialized_accepted_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            now = 20_000
            donor = 'lean/PEqualNP/Outside/L_meta_donor.lean'
            proof = 'lean/PEqualNP/Outside/V_meta_1__k3.lean'
            source = b'theorem witness : True := trivial\n'
            with desk.writer(work) as db, db:
                db.execute(lifecycle.SCHEMA)
                for name, phase, closed, pending in (('done', 'submitted', 'submitted', False),
                                                     ('active', 'pr_wait', None, False),
                                                     ('fenced', 'submitted', 'submitted', True)):
                    stage = work / 'verify/lifecycle' / name / '1'
                    tree = stage / 'attempt.fixture/tree'
                    tree.mkdir(parents=True)
                    stage.chmod(0o700)
                    (tree / donor).parent.mkdir(parents=True)
                    (tree / donor).write_text('accepted donor\n')
                    for command in (('init', '-q', '--template='), ('add', donor),
                                    ('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net',
                                     'commit', '-qm', 'accepted')):
                        prune_runs._git(tree, *command).check_returncode()
                    pin = prune_runs._git(tree, 'rev-parse', 'HEAD').stdout.decode().strip()
                    (tree / proof).write_bytes(source)
                    ready = dict(path=proof, base=pin)
                    evidence = json.dumps(dict(attempt='attempt.fixture', ready=ready))
                    (stage / 'publisher-ready.json').write_text(evidence)
                    db.execute('INSERT INTO lease(id,gap,receipt,expiry,closed) VALUES(?,?,?,?,?)',
                               (name, name, b'{}', now + 1000, closed))
                    db.execute('''INSERT INTO lead_job(lease,cap_hash,run,base,phase,revision,ready,
                                  commit_sha,source_sha,pr) VALUES(?,?,?,?,?,1,?,?,?,1)''',
                               (name, name.encode(), str(work/'runs'/name), pin, phase,
                                json.dumps(ready), '1' * 40, sha256(source).hexdigest()))
                    db.execute("""INSERT INTO request(id,action,gap,lease,sent,floor,received,outcome)
                                  VALUES(?,'release',?,?,?,?,?,?)""",
                               (name, name, name, 100, 0, 101, 'released'))
                    if pending:
                        db.execute("""INSERT INTO request(id,action,gap,lease,sent,floor)
                                      VALUES('unresolved','beat',?,?,102,0)""", (name, name))
                self.assertEqual(prune_runs.prune_checker.sweep(
                    work, db, now - prune_runs.RETENTION, apply=True, limit=4,
                    git=prune_runs._git, in_use=lambda _: False), 1)
            for name in ('done', 'active', 'fenced'):
                stage = work / 'verify/lifecycle' / name / '1'
                tree = stage / 'attempt.fixture/tree'
                self.assertEqual((tree / donor).exists(), name != 'done')
                self.assertEqual((tree / proof).read_bytes(), source)
                if name == 'done':
                    self.assertEqual(prune_runs._git(tree, 'show', f'HEAD:{donor}').stdout, b'accepted donor\n')


    def test_worker_compaction_keeps_modified_tracked_untracked_and_ignored_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve()
            git = prune_runs._git
            git(tree, 'init', '-q', '--template=').check_returncode()
            outside = tree / 'lean/PEqualNP/Outside'
            outside.mkdir(parents=True)
            (tree / '.gitignore').write_text('*.private\n')
            (outside / 'donor.lean').write_text('accepted donor\n')
            (outside / 'changed.lean').write_text('accepted original\n')
            git(tree, 'add', '.').check_returncode()
            git(tree, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net',
                'commit', '-qm', 'accepted').check_returncode()
            (outside / 'changed.lean').write_text('local modification\n')
            (outside / 'proof.lean').write_text('untracked proof\n')
            (outside / 'cache.private').write_text('ignored evidence\n')
            with patch.object(prune_runs.prune_worker, 'MIN_DIRECTORY_BYTES', 0):
                self.assertTrue(prune_runs.prune_worker.compact(tree, git=git, apply=True))
            self.assertFalse((outside / 'donor.lean').exists())
            self.assertEqual((outside / 'changed.lean').read_text(), 'local modification\n')
            self.assertEqual((outside / 'proof.lean').read_text(), 'untracked proof\n')
            self.assertEqual((outside / 'cache.private').read_text(), 'ignored evidence\n')
            self.assertEqual(git(tree, 'show', 'HEAD:lean/PEqualNP/Outside/donor.lean').stdout, b'accepted donor\n')


if __name__ == '__main__':
    unittest.main()
