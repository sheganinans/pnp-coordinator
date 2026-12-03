from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import desk
import lifecycle
import prune_runs


class PruneRuns(unittest.TestCase):
    def test_watch_distinguishes_real_shared_lock_deferral_from_unsafe_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            with desk.writer(work):
                pass

            def stop(_delay):
                raise StopIteration

            def one_pass():
                argv = ['prune_runs.py', 'watch', '--storage-root-uuid', 'fixture-root']
                with (patch.object(desk, 'WORK', work), patch.object(sys, 'argv', argv),
                      patch.object(prune_runs, 'time', SimpleNamespace(sleep=stop)),
                      redirect_stdout(StringIO()) as out, self.assertRaises(StopIteration)):
                    prune_runs.main()
                return out.getvalue().splitlines()[1:]

            with desk._desk_lock(work, 'run-prune.lock', 'fixture archive owns cleanup'):
                self.assertEqual(one_pass(), [
                    'prune deferred: shared run-prune.lock busy (storage sample, tree cleanup)',
                ])
            self.assertFalse((work / 'archive-storage.jsonl').exists())
            (work / 'desk').chmod(0o755)
            self.assertEqual(one_pass(), [
                'prune fault: storage sample unavailable (DeskError)',
                'prune fault: DeskError',
            ])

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
                argv = ['prune_runs.py', 'apply', '--storage-mount', str(base), '--storage-uuid', 'not-a-mount']
                with (patch.object(desk, 'WORK', work), patch.object(sys, 'argv', argv),
                      patch.object(prune_runs.time, 'time', return_value=now),
                      redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err,
                      self.assertRaises(SystemExit) as exit):
                    prune_runs.main()
                self.assertEqual(exit.exception.code, 1)
                self.assertIn('prune fault: storage sample unavailable', out.getvalue())
                self.assertIn('ordinary prune pass completed', err.getvalue())
                self.assertFalse((work / 'archive-storage.jsonl').exists())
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


if __name__ == '__main__':
    unittest.main()
