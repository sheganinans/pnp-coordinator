from contextlib import redirect_stdout
import fcntl
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import prune_runs

try:
    import opportunity_workspace as workspace
except ModuleNotFoundError as exc:
    if exc.name != 'opportunity_workspace':
        raise
    workspace = None


@unittest.skipIf(workspace is None, 'Recovery workspace source is not in this checkout')
class PruneRecovery(unittest.TestCase):
    def test_vacated_generated_only_and_idempotent(self):
        fixtures = Path(__file__).parent / '.workdir'
        fixtures.mkdir(exist_ok=True)
        git_dir = str(Path(shutil.which('git')).parent)
        with tempfile.TemporaryDirectory(dir=fixtures) as tmp, patch.object(
                workspace, 'SYSTEM_BIN', f'{git_dir}:{workspace.SYSTEM_BIN}'):
            work = Path(tmp)
            mirror = work / workspace.MIRROR
            source = work / 'source'
            source.mkdir()
            mirror.mkdir(parents=True)
            workspace._git(source, 'init', '-q', '--template=')
            outside = source / 'lean/PEqualNP/Outside'
            outside.mkdir(parents=True)
            (outside / 'donor.lean').write_text('read via git show\n')
            (source / 'lean/source.lean').write_text('accepted\n')
            inputs = (b'leanprover/lean4:v4.36.0\n', b'{"packages":[{"name":"mathlib"}]}\n')
            runtime = work / 'runtime'
            tools = runtime / 'elan/toolchains/leanprover--lean4---v4.36.0/bin'
            tools.mkdir(parents=True)
            for name in ('lean', 'lake', 'cadical'):
                (tools / name).touch(mode=0o700)
            compiled = runtime / 'packages/mathlib/.lake/build/lib/lean'
            compiled.mkdir(parents=True)
            (compiled / 'Mathlib.olean').touch()
            for name, contents in zip(workspace.PINS, inputs):
                (source / 'lean' / name).write_bytes(contents)
                (runtime / name).write_bytes(contents)
            workspace._git(source, 'add', 'lean')
            workspace._git(source, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.net',
                           'commit', '-qm', 'accepted')
            pin = workspace._ref(source, 'HEAD^{commit}')
            workspace._git(mirror, 'init', '-q', '--bare', '--template=')
            shutil.copytree(source / '.git/objects', mirror / 'objects', dirs_exist_ok=True)
            workspace._git(mirror, 'update-ref', workspace.ACCEPTED, pin)
            attempts = work / 'proof-recovery/attempts'
            attempts.mkdir(parents=True)
            database = attempts.parent / 'research.sqlite3'
            cases = ['eligible', 'active', 'interrupted', 'locked', 'hidden', 'unknown', 'missing-pin',
                     'bad-session', 'fresh', 'missing-scratch', 'local-ref', 'changed', 'in-use',
                     'bad-scratch', 'linked-child-artifact']
            ids = {name: f'{i:064x}' for i, name in enumerate(cases, 1)}
            now = 10000

            def receipt(path, value):
                path.write_text(json.dumps(value, sort_keys=True))

            with sqlite3.connect(database) as db:
                db.execute('CREATE TABLE research(id TEXT PRIMARY KEY, phase TEXT, capsule TEXT, result TEXT)')
                for name, key in ids.items():
                    attempt = attempts / key
                    attempt.mkdir(mode=0o700)
                    workspace.prepare(work, pin, attempt)
                    root = attempt / 'proof-workspace'
                    (root / 'shell.lock').touch(mode=0o600)
                    with tarfile.open(root / 'scratch.tar', 'w') as archive:
                        entry = tarfile.TarInfo('hypothesis')
                        entry.type = tarfile.DIRTYPE
                        archive.addfile(entry)
                    (root / 'scratch.tar').chmod(0o400)
                    session = attempt / 'sessions'
                    (session / 'child').mkdir(parents=True)
                    (session / 'child/attachment').write_bytes(b'unique child evidence')
                    transcript = b'{"type":"session"}\n'
                    (session / 'research.jsonl').write_bytes(transcript)
                    recorded_pin = 'f' * 40 if name == 'missing-pin' else pin
                    receipt(attempt / 'opportunity-launch.json', {'accepted_pin': recorded_pin,
                                                                  'transcript': 'sessions/research.jsonl'})
                    receipt(attempt / 'opportunity-session.json', {'session_id': 'session', 'transcript_sha256':
                        '0' * 64 if name == 'bad-session' else sha256(transcript).hexdigest()})
                    result = {'decision': 'route', 'approach': 'recorded'}
                    receipt(attempt / 'opportunity-result.json', {'status': 'complete', 'decision': 'route',
                        'session_id': 'session', 'result_sha256': sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()})
                    mtime = now if name == 'fresh' else 1
                    os.utime(attempt / 'opportunity-result.json', (mtime, mtime))
                    phase = {'active': 'model', 'interrupted': 'interrupted'}.get(name, 'finding')
                    db.execute('INSERT INTO research VALUES (?,?,?,?)', (key, phase,
                               json.dumps({'accepted_pin': recorded_pin}), json.dumps(result)))

            def tree(name):
                return attempts / ids[name] / 'proof-workspace/accepted'

            workspace._git(tree('hidden'), 'update-index', '--assume-unchanged', 'lean/source.lean')
            (tree('hidden') / 'lean/source.lean').write_text('hidden evidence\n')
            (tree('changed') / 'lean/source.lean').write_text('ordinary dirty\n')
            (tree('unknown') / 'not-in-git').mkdir()
            (tree('local-ref') / '.git/refs/heads/other').write_text(pin + '\n')
            (tree('missing-scratch').parent / 'scratch.tar').unlink()
            bad_scratch = tree('bad-scratch').parent / 'scratch.tar'
            bad_scratch.chmod(0o600)
            bad_scratch.write_bytes(b'x' * 10240)
            bad_scratch.chmod(0o400)
            linked = tree('linked-child-artifact')
            (linked.parent.parent / 'sessions/child/accepted-source').symlink_to(linked / 'lean/source.lean')

            def retained():
                return {path.relative_to(attempts): path.read_bytes() for path in attempts.rglob('*')
                        if path.is_file() and 'accepted' not in path.relative_to(attempts).parts}

            def sweep(apply):
                after = ''
                output = io.StringIO()
                with redirect_stdout(output):
                    for _ in cases:
                        after = prune_runs._recovery(work, apply=apply, after=after, limit=2, now=now)
                        if not after:
                            break
                return output.getvalue()

            original = retained()

            def command(*args):
                output = io.StringIO()
                with (redirect_stdout(output), patch('sys.argv', ['prune_runs.py', *args]),
                      patch.object(prune_runs.desk, 'WORK', work), patch.object(prune_runs.time, 'time', return_value=now)):
                    prune_runs.main()
                return output.getvalue()

            locked_file = tree('locked').parent / 'shell.lock'
            process = subprocess.Popen(['sleep', '30'], cwd=tree('in-use'))
            try:
                with locked_file.open('rb') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertIn(f'eligible {ids["eligible"]} ', command('--recovery-attempt', ids['eligible']))
                    command('apply', '--recovery-attempt', ids['locked'])
                    self.assertTrue(tree('eligible').is_dir())
                    plan = sweep(False)
                    self.assertIn(f'eligible {ids["eligible"]} {pin} eligible_allocated_bytes=', plan, plan)
                    self.assertEqual(plan.count(' eligible '), 1, plan)
                    self.assertTrue(all(tree(name).is_dir() for name in cases))
                    expected = sum(p.lstat().st_blocks * 512 for p in (tree('eligible'), *tree('eligible').rglob('*')))
                    applied = sweep(True)
                    self.assertIn(f'removed {ids["eligible"]} {pin} removed_allocated_bytes={expected}', applied, applied)
                    self.assertEqual(applied.count(' removed '), 1, applied)
                    self.assertFalse(tree('eligible').exists())
                    self.assertTrue(all(tree(name).is_dir() for name in cases[1:]))
                    self.assertEqual(retained(), original)
                    self.assertNotIn(' removed ', sweep(True))

                    # Recreate with the identical provisioner; verify both materialized and sparse inputs.
                    attempt = attempts / ids['eligible']
                    restore = attempts / ('e' * 64)
                    restore.mkdir(mode=0o700)
                    workspace.prepare(work, pin, restore)
                    restored = restore / 'proof-workspace/accepted'
                    self.assertEqual((restored / 'lean/source.lean').read_bytes(), b'accepted\n')
                    self.assertEqual(workspace._git(mirror, 'show', pin + ':lean/PEqualNP/Outside/donor.lean').stdout,
                                     b'read via git show\n')
                    self.assertEqual((attempt / 'proof-workspace/scratch.tar').read_bytes(),
                                     original[Path(ids['eligible']) / 'proof-workspace/scratch.tar'])

                    # A previously active, low-hash ID becomes terminal after the frozen cohort.
                    with sqlite3.connect(database) as db:
                        db.execute("UPDATE research SET phase='finding' WHERE id=?", (ids['active'],))
                    os.utime(tree('active').parent.parent / 'opportunity-result.json', (now + 1, now + 1))
                    for name in ('hidden', 'changed'):
                        (tree(name) / 'lean/source.lean').write_text('accepted\n')
                    workspace._git(tree('hidden'), 'update-index', '--no-assume-unchanged', 'lean/source.lean')
                    later = now + prune_runs.RETENTION + 1
                    boundary = prune_runs._initialize(work, later)
                    self.assertEqual(boundary, now - prune_runs.RETENTION)
                    psi = work / 'psi'
                    psi.mkdir()
                    (psi / 'io').write_text('full avg10=77.68 avg60=0.00 avg300=0.00 total=1\n')
                    (psi / 'memory').write_text('full avg10=0.00 avg60=0.00 avg300=0.00 total=1\n')
                    with patch.object(prune_runs.prune_backlog, '_pressure_clear', side_effect=AssertionError):
                        prune_runs._routine(work, later, boundary, 1, True)
                    self.assertFalse(tree('active').exists())
                    self.assertFalse(prune_runs._backlog_chunk(work, later, True, psi))
                    self.assertTrue(tree('hidden').exists() and tree('changed').exists())

                    # Missing PSI also defers old copies. Low pressure admits exactly one.
                    (psi / 'io').unlink()
                    self.assertFalse(prune_runs._backlog_chunk(work, later, True, psi))
                    (psi / 'io').write_text('full avg10=0.00 avg60=0.00 avg300=0.00 total=1\n')
                    self.assertTrue(prune_runs._backlog_chunk(work, later, True, psi))
                    self.assertFalse(tree('hidden').exists())
                    self.assertTrue(tree('changed').exists())
                    self.assertTrue(tree('fresh').exists())
                    self.assertEqual(prune_runs._initialize(work, later + 1), boundary)
                    # Dirty/unknown historical trees also consume one inspection, not the entire chunk.
                    self.assertTrue(prune_runs._backlog_chunk(work, later + 1, True, psi))
                    self.assertTrue(tree('fresh').exists())
                    for _ in cases:
                        self.assertTrue(prune_runs._backlog_chunk(work, later + 1, True, psi))
                        if not tree('fresh').exists():
                            break
                    self.assertFalse(tree('fresh').exists())
                    self.assertTrue(tree('changed').exists())
                    self.assertEqual(retained()[Path(ids['changed']) / 'sessions/child/attachment'],
                                     original[Path(ids['changed']) / 'sessions/child/attachment'])
            finally:
                process.terminate()
                process.wait(timeout=5)
