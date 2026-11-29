from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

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
            cases = {
                'eligible': ('release', 'released'),
                'active': ('working', None),
                'dirty': ('release', 'released'),
                'fresh': ('release', 'released'),
                'in-use': ('release', 'released'),
                'ignored': ('release', 'released'),
                'operator-released': ('working', 'released'),
                'operator-gone': ('working', 'gone'),
                'operator-pending': ('working', 'released'),
                'operator-blocked': ('blocked', 'released'),
                'operator-mismatched': ('working', 'released'),
                'operator-wrong-gap': ('working', 'released'),
                'operator-revised': ('working', 'released'),
                'operator-with-source': ('working', 'released'),
                'operator-with-pr': ('working', 'released'),
            }
            eligible = {'eligible', 'operator-released'}
            with desk.writer(work) as db, db:
                db.execute(lifecycle.SCHEMA)
                for n, (name, (phase, outcome)) in enumerate(cases.items(), 1):
                    run = work / 'runs' / name
                    run.mkdir()
                    runs[name] = run
                    (run / 'work.md').write_text('prior results\n')
                    (run / 'brief.md').write_text('original statement\n')
                    (run / 'scratch').mkdir()
                    (run / 'scratch/replay.log').write_text('evidence\n')
                    git('worktree', 'add', '--quiet', '--detach', str(run / 'tree'), pin)
                    token, gap = str(n), f'L-meta-{n}'
                    closed = 'other' if outcome else None
                    db.execute('INSERT INTO lease(id,gap,receipt,expiry,closed) VALUES(?,?,?,?,?)',
                               (token, gap, b'{}', now + 1000, closed))
                    db.execute('''INSERT INTO lead_job(lease,cap_hash,run,base,phase,revision,source,pr)
                                  VALUES(?,?,?,?,?,?,?,?)''',
                               (token, bytes([n]), str(run), pin, phase, int(name == 'operator-revised'),
                                b'candidate' if name == 'operator-with-source' else None,
                                123 if name == 'operator-with-pr' else None))
                    if outcome:
                        released = now - (10 if name == 'fresh' else prune_runs.RETENTION + 1)
                        reason = 'out_of_time' if name == 'operator-mismatched' else closed
                        request_gap = 'L-meta-999' if name == 'operator-wrong-gap' else gap
                        db.execute("""INSERT INTO request(id,action,gap,lease,reason,sent,floor,received,outcome)
                                   VALUES(?,'release',?,?,?,?,?,?,?)""",
                                   (token, request_gap, token, reason, released - 1, 0, released, outcome))
                    if name == 'operator-pending':
                        db.execute("""INSERT INTO request(id,action,gap,lease,sent,floor)
                                   VALUES(?,'beat',?,?,?,?)""",
                                   ('pending', gap, token, now - 1, 0))
            (runs['dirty'] / 'tree/user-notes.txt').write_text('do not delete\n')
            for name in ('eligible', 'ignored'):
                (runs[name] / 'tree/lean/.lake').mkdir(parents=True)
            (runs['eligible'] / 'tree/lean/.lake/build').mkdir()
            (runs['ignored'] / 'tree/lean/.lake/manual-backup').write_text('keep\n')
            process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                       cwd=runs['in-use'] / 'tree')
            try:
                self.assertEqual(prune_runs.sweep(work, now=now), len(eligible))
                for name in eligible:
                    self.assertTrue((runs[name] / 'tree').is_dir())

                # A lease still in its retention period at activation ages into the routine lane.
                cutoff = prune_runs._initialize(work, now)
                later = now + prune_runs.RETENTION
                prune_runs._routine(work, later, cutoff, 24, False)
                self.assertFalse((runs['fresh'] / 'tree').exists())
                self.assertTrue(all((runs[name] / 'tree').exists() for name in eligible))
                psi = work / 'psi'
                psi.mkdir()
                with desk._desk_lock(work, 'run-prune.lock', 'fixture holds the prune lock'):
                    self.assertFalse(prune_runs._backlog_chunk(work, later, False, psi))
                (psi / 'memory').write_text('full avg10=0.00\n')
                (psi / 'io').write_text('full avg10=0.00\n')
                self.assertTrue(prune_runs._backlog_chunk(work, later, False, psi))
                for _ in cases:
                    prune_runs._backlog_chunk(work, later, False, psi)
                    if not (runs['eligible'] / 'tree').exists():
                        break
                self.assertFalse((runs['eligible'] / 'tree').exists())
                self.assertTrue((runs['operator-released'] / 'tree').exists())
                self.assertEqual(prune_runs._initialize(work, later + 1), cutoff)
                for _ in cases:
                    prune_runs._backlog_chunk(work, later + 1, False, psi)
                    if not (runs['operator-released'] / 'tree').exists():
                        break
                self.assertFalse((runs['operator-released'] / 'tree').exists())
                eligible.add('fresh')
                self.assertEqual(prune_runs.sweep(work, apply=True, now=later), 0)
                for name, run in runs.items():
                    self.assertEqual((run / 'scratch/replay.log').read_text(), 'evidence\n')
                    self.assertEqual((run / 'work.md').read_text(), 'prior results\n')
                    self.assertEqual((run / 'tree').is_dir(), name not in eligible, name)
                self.assertEqual(git('rev-parse', 'upstream/main'), pin)
            finally:
                process.terminate()
                process.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
