from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import lifecycle_runner as runner


class OmpRestorePlanTests(unittest.TestCase):
    def setUp(self):
        stage = tempfile.TemporaryDirectory()
        self.addCleanup(stage.cleanup)
        self.root = Path(stage.name) / 'checkout with spaces'
        self.script = self.root / 'ops/ec2-workers.sh'
        self.script.parent.mkdir(parents=True)
        shutil.copyfile(Path(__file__).resolve().parent / 'ops/ec2-workers.sh', self.script)
        home = Path(stage.name) / 'home'
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith('XDG_') and key not in ('PNP_BWRAP', 'PNP_PYSAT_PYTHON')}
        self.env.update(HOME=str(home), XDG_STATE_HOME=str(home / 'live state'),
                        XDG_RUNTIME_DIR=str(home / 'live runtime'))

    def plan(self, *args):
        return subprocess.run(['bash', str(self.script), *args], cwd=self.root.parent,
                              env=self.env, capture_output=True, text=True)

    def test_restore_emits_runtime_and_cache_preflights_before_disarm_and_services(self):
        runtime = Path(self.env['XDG_STATE_HOME']) / 'pnp/runtime'
        python = str(runtime / 'python/bin/python3')
        for args, level in (((), 'solid'), (('solid',), 'solid'), (('warmup',), 'warmup')):
            with self.subTest(args=args):
                plan = self.plan('plan-restore', *args)
                self.assertEqual(plan.returncode, 0, plan.stderr)
                start, guard, cd, preflight, warm, disarm, *units, end = map(shlex.split, plan.stdout.splitlines())
                self.assertEqual((start, guard, cd, end),
                                 (['('], ['set', '-e'], ['cd', '--', str(self.root)], [')']))
                self.assertEqual(disarm[0], 'env')
                self.assertEqual(disarm[-4:], [python, '-u', 'desk.py', 'disarm'])
                self.assertEqual(preflight, disarm[:-2] + ['lifecycle_runner.py', 'check-runtime'])
                self.assertEqual(warm, disarm[:-2] + ['lifecycle_runner.py', 'warm-object-cache'])
                self.assertIn(f'PNP_BWRAP={self.root}/.workdir/lifecycle-bwrap/bin/bwrap', preflight)
                self.assertIn('OMP_PROFILE=pnp-live', disarm)
                self.assertIn(f'XDG_STATE_HOME={self.env["XDG_STATE_HOME"]}', disarm)
                self.assertIn(f'XDG_RUNTIME_DIR={self.env["XDG_RUNTIME_DIR"]}', disarm)
                self.assertTrue(any(arg.startswith(f'PATH={runtime}/python/bin:') for arg in disarm))
                self.assertEqual(len(units), 3)
                for unit, (name, argv) in zip(units, (
                    ('desk', ['desk.py', 'schedule', '--ordinary-only', '--level', level]),
                    ('dispatch', ['dispatch_sweep.py', 'watch']),
                    ('lifecycle', ['lifecycle_runner.py', 'run']),
                )):
                    self.assertEqual(unit[:3], ['systemd-run', '--user', f'--unit=pnp-ec2-{name}.service'])
                    self.assertIn(f'--working-directory={self.root}', unit)
                    self.assertEqual([arg for arg in unit if arg.startswith('--setenv=')],
                                     [f'--setenv={arg}' for arg in disarm[1:-4]])
                    self.assertEqual(unit[unit.index(python):], [python, '-u', *argv])
        self.assertFalse((self.root / '.workdir').exists())
        self.assertFalse(runtime.exists())

    def test_selected_pysat_environment_flows_only_to_preparation(self):
        python = self.root / 'approved solver/bin/python'
        self.env['PNP_PYSAT_PYTHON'] = str(python)
        flag = f'--setenv=PNP_PYSAT_PYTHON={python}'
        plan = self.plan('plan', 'dispatch')
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertIn(flag, shlex.split(plan.stdout))
        restore = self.plan('plan-restore')
        self.assertEqual(restore.returncode, 0, restore.stderr)
        commands = [shlex.split(line) for line in restore.stdout.splitlines()]
        self.assertEqual([line[2] for line in commands if flag in line], ['--unit=pnp-ec2-dispatch.service'])

    def test_scoped_lifecycle_plan_refuses_before_service_on_failed_preflight(self):
        runtime = Path(self.env['XDG_STATE_HOME']) / 'pnp/runtime'
        python = runtime / 'python/bin/python3'
        python.parent.mkdir(parents=True)
        self.env['PNP_BWRAP'] = str(self.root / 'approved bwrap')
        self.env['PNP_NATIVE_PUBLICATIONS_INDEX'] = str(self.root / 'projection.json')
        plan = self.plan('plan', 'lifecycle')
        self.assertEqual(plan.returncode, 0, plan.stderr)
        _, _, _, preflight, unit, _ = map(shlex.split, plan.stdout.splitlines())
        self.assertIn(f'PATH={runtime}/python/bin:{runtime}/git/bin:{runtime}/node/bin:'
                      f'{runtime}/gh/bin:', next(arg for arg in preflight if arg.startswith('PATH=')))
        self.assertEqual(unit[:3], ['systemd-run', '--user', '--unit=pnp-ec2-lifecycle.service'])
        self.assertEqual(unit[-4:], [str(python), '-u', 'lifecycle_runner.py', 'run'])
        self.assertEqual([x for x in unit if x.startswith('--setenv=')], [
            *(f'--setenv={x}' for x in preflight[1:-4]),
            f'--setenv=PNP_NATIVE_PUBLICATIONS_INDEX={self.env["PNP_NATIVE_PUBLICATIONS_INDEX"]}',
        ])
        shim = self.root.parent / 'shim'
        shim.mkdir()
        bash = shutil.which('bash')
        marker = shim / 'launched'
        systemd = shim / 'systemd-run'
        systemd.write_text(f'#!{bash}\nprintf "%s\\n" "$@" > {shlex.quote(str(marker))}\n')
        systemd.chmod(0o700)
        env = {**self.env, 'PATH': f'{shim}:{self.env["PATH"]}'}
        for code in (27, 0):
            python.write_text(f'#!{bash}\nexit {code}\n')
            python.chmod(0o700)
            result = subprocess.run([bash], input=plan.stdout, cwd=self.root.parent,
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertEqual(marker.exists(), code == 0)
        self.assertEqual(marker.read_text().splitlines(), unit[1:])
        self.assertFalse((self.root / '.workdir').exists())

    def test_runtime_preflight_rejects_missing_or_old_checkout_runtime(self):
        work = self.root / '.workdir'
        work.mkdir()
        store = self.root.parent / 'store'
        store.mkdir()
        self.env['PNP_BWRAP'] = str(store / 'bwrap')

        def check():
            return subprocess.run([sys.executable, '-B', '-c',
                                   'import sys; from pathlib import Path; import lifecycle_runner as runner;'
                                   'runner.desk.WORK = Path(sys.argv[1]); runner.publisher.STORE = Path(sys.argv[2]);'
                                   'sys.executable = str(runner.publisher.STORE / "bin/python3");'
                                   'sys.argv[1:] = ["check-runtime"]; runner.main()',
                                   str(work), str(store)],
                                  cwd=Path(__file__).resolve().parent, env=self.env,
                                  capture_output=True, text=True)

        preflight = check()
        self.assertEqual(preflight.returncode, 1)
        self.assertIn('trusted Bubblewrap is not installed', preflight.stderr)
        Path(self.env['PNP_BWRAP']).symlink_to(shutil.which('true'))
        old = self.root.parent / 'runtime-install.old'
        for path in ('elan/bin/lake', 'packages/mathlib/.lake/build/lib/lean/Mathlib.olean'):
            file = old / path
            file.parent.mkdir(parents=True)
            file.touch()
        (work / 'runtime').symlink_to(old, target_is_directory=True)
        preflight = check()
        self.assertEqual(preflight.returncode, 1)
        self.assertIn('private pinned Lean runtime or Nix store is missing', preflight.stderr)
        (work / 'runtime').unlink()
        old.rename(work / 'runtime-install.new')
        (work / 'runtime').symlink_to('runtime-install.new', target_is_directory=True)
        tools = store / 'bin'
        tools.mkdir()
        executable = tools / 'python3'
        shutil.copyfile(shutil.which('true'), executable)
        executable.chmod(0o700)
        for name in (*runner.publisher.TOOLS, 'gh', 'ssh'):
            if name != 'node':
                (tools / name).symlink_to(executable)
        self.env['PATH'] = str(tools)
        preflight = check()
        self.assertEqual(preflight.returncode, 1)
        self.assertIn('missing trusted runtime command: node', preflight.stderr)
        (tools / 'node').symlink_to(executable)
        preflight = check()
        self.assertEqual(preflight.returncode, 0, preflight.stderr)
        self.assertFalse((work / 'desk').exists())

    @unittest.skipUnless(shutil.which('git'), 'local Git required')
    def test_diagnostic_attach_follows_relocated_runtime_but_rejects_an_old_link(self):
        script = self.root / 'proof.sh'
        shutil.copyfile(Path(__file__).resolve().parent / 'proof.sh', script)
        work = self.root / '.workdir'
        tree = work / 'runs' / 'one' / 'tree'
        (tree / 'lean').mkdir(parents=True)
        subprocess.run(['git', '-C', str(tree), 'init', '-q'], env=self.env, check=True)
        old, new = work / 'runtime-install.old', work / 'runtime-install.new'
        for install in (old, new):
            (install / 'elan/bin').mkdir(parents=True)
            lake = install / 'elan/bin/lake'
            lake.touch(mode=0o700)
            prebuilt = install / 'packages/mathlib/.lake/build/lib/lean/Mathlib.olean'
            prebuilt.parent.mkdir(parents=True)
            prebuilt.touch()
            for name in ('lean-toolchain', 'lake-manifest.json'):
                (install / name).write_text('pin\n')
                (tree / 'lean' / name).write_text('pin\n')
        runtime = work / 'runtime'
        runtime.symlink_to(old.name)
        target = tree / 'lean/.lake/packages'

        def attach():
            return subprocess.run(['bash', str(script), 'attach'], capture_output=True, text=True,
                                  env=self.env | {'PNP_TREE': str(tree)})

        before = attach()
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(target.resolve(), old / 'packages')
        link = target.readlink()
        runtime.unlink()
        runtime.symlink_to(new.name)
        after = attach()
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(target.resolve(), new / 'packages')
        self.assertEqual(target.readlink(), link)

        target.unlink()
        target.symlink_to(old / 'packages')
        failed = attach()
        self.assertEqual(failed.returncode, 1)
        self.assertIn('unexpected packages', failed.stderr)
        self.assertEqual(target.resolve(), old / 'packages')

    def test_warm_object_cache_reports_missing_trusted_checkout(self):
        work = self.root / '.workdir'
        with (patch.object(runner.desk, 'WORK', work),
              patch.object(sys, 'argv', ['lifecycle_runner.py', 'warm-object-cache']),
              redirect_stderr(io.StringIO()) as stderr,
              self.assertRaises(SystemExit) as stopped):
            runner.main()
        self.assertEqual(stopped.exception.code, 1)
        self.assertEqual(stderr.getvalue(), 'verifier object cache warmup failed: '
                         'expected a direct trusted proof checkout under .workdir\n')
        self.assertFalse(work.exists())

    @unittest.skipUnless(shutil.which('git'), 'local Git required')
    def test_warm_object_cache_uses_accepted_ref_and_skips_an_already_warm_pin(self):
        work = self.root / '.workdir'
        base = work / 'proofs'
        base.mkdir(parents=True)
        cache = work / 'verifier-objects.git'
        pub = runner.publisher
        git = Path(shutil.which('git')).resolve()
        with (patch.object(runner.desk, 'WORK', work),
              patch.object(runner.desk, 'authority', side_effect=AssertionError('opened desk authority')),
              patch.object(runner, 'Runner', side_effect=AssertionError('opened lifecycle ledger')),
              patch.object(pub, '_sandbox_runtime', side_effect=AssertionError('checked sandbox runtime')),
              patch.object(pub, '_tool', return_value=git),
              patch.object(sys, 'argv', ['lifecycle_runner.py', 'warm-object-cache']),
              redirect_stdout(io.StringIO()) as stdout):
            pubgit = pub._git
            pubgit(base, 'init', '-q', '--object-format=sha1', '--template=')
            pubgit(base, 'config', 'user.name', 'Fixture')
            pubgit(base, 'config', 'user.email', 'fixture@example.net')
            (base / 'accepted').write_bytes(b'fixture\n')
            pubgit(base, 'add', 'accepted')
            pubgit(base, 'commit', '-qm', 'accepted')
            accepted = pub._digest(pubgit(base, 'rev-parse', 'HEAD'))
            pubgit(base, 'update-ref', pub.UPSTREAM_REF, accepted)
            pubgit(base, 'commit', '--allow-empty', '-qm', 'checker checkout')

            runner.main()
            self.assertEqual(pubgit(cache, 'for-each-ref', '--format=%(refname) %(objectname)'),
                             f'{pub.CACHE_REF} {accepted}\n'.encode())
            self.assertEqual(pubgit(cache, 'show', f'{pub.CACHE_REF}:accepted'), b'fixture\n')
            for name in ('alternates', 'http-alternates'):
                self.assertFalse(os.path.lexists(cache / 'objects/info' / name))
            ref = cache / pub.CACHE_REF
            before = ref.stat()
            with patch.object(pub, '_git', wraps=pubgit) as operations:
                runner.main()
            self.assertFalse(any('fetch' in op.args for op in operations.call_args_list))
            after = ref.stat()
            self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))
            self.assertEqual(stdout.getvalue().splitlines(), ['verifier accepted-object cache warmed'] * 2)

    def test_restore_rejects_invalid_selection_without_printing_commands(self):
        for args in (('',), ('hard',), ('warmup', 'desk')):
            with self.subTest(args=args):
                plan = self.plan('plan-restore', *args)
                self.assertEqual(plan.returncode, 2)
                self.assertEqual(plan.stdout, '')

    def test_legacy_plan_retains_existing_worker_commands(self):
        plan = self.plan('plan')
        self.assertEqual(plan.returncode, 0, plan.stderr)
        commands = [shlex.split(line) for line in plan.stdout.splitlines()]
        self.assertEqual([command[2] for command in commands], [
            f'--unit=pnp-ec2-{name}.service' for name in (
                'desk', 'dispatch', 'lifecycle', 'repair', 'policy', 'prune',
                'frontier', 'desk-observe', 'board-observe', 'donor-index',
            )
        ])
        desk = self.plan('plan', 'desk')
        self.assertEqual(desk.returncode, 0, desk.stderr)
        self.assertEqual(desk.stdout, plan.stdout.splitlines(keepends=True)[0])
        self.assertEqual(commands[0][-2:], ['desk.py', 'schedule'])
        donor = self.plan('plan', 'donor-index')
        self.assertEqual(donor.returncode, 0, donor.stderr)
        self.assertEqual(donor.stdout, plan.stdout.splitlines(keepends=True)[-1])
        self.assertIn(f'--working-directory={self.root}', commands[-1])
        self.assertEqual(commands[-1][-3:], ['-u', 'donor_index.py', 'watch'])


if __name__ == '__main__':
    unittest.main()
