import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest


class OmpRestorePlanTests(unittest.TestCase):
    def setUp(self):
        stage = tempfile.TemporaryDirectory()
        self.addCleanup(stage.cleanup)
        self.root = Path(stage.name) / 'checkout with spaces'
        self.script = self.root / 'ops/ec2-workers.sh'
        self.script.parent.mkdir(parents=True)
        shutil.copyfile(Path(__file__).resolve().parent / 'ops/ec2-workers.sh', self.script)
        home = Path(stage.name) / 'home'
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('XDG_')}
        self.env.update(HOME=str(home), XDG_STATE_HOME=str(home / 'live state'),
                        XDG_RUNTIME_DIR=str(home / 'live runtime'))

    def plan(self, *args):
        return subprocess.run(['bash', str(self.script), *args], cwd=self.root.parent,
                              env=self.env, capture_output=True, text=True)

    def test_restore_emits_disarm_then_only_selected_services(self):
        runtime = Path(self.env['XDG_STATE_HOME']) / 'pnp/runtime'
        python = str(runtime / 'python/bin/python3')
        for args, level in (((), 'solid'), (('solid',), 'solid'), (('warmup',), 'warmup')):
            with self.subTest(args=args):
                plan = self.plan('plan-restore', *args)
                self.assertEqual(plan.returncode, 0, plan.stderr)
                start, guard, cd, disarm, *units, end = map(shlex.split, plan.stdout.splitlines())
                self.assertEqual((start, guard, cd, end),
                                 (['('], ['set', '-e'], ['cd', '--', str(self.root)], [')']))
                self.assertEqual(disarm[0], 'env')
                self.assertEqual(disarm[-4:], [python, '-u', 'desk.py', 'disarm'])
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
                'frontier', 'desk-observe', 'board-observe',
            )
        ])
        desk = self.plan('plan', 'desk')
        self.assertEqual(desk.returncode, 0, desk.stderr)
        self.assertEqual(desk.stdout, plan.stdout.splitlines(keepends=True)[0])
        self.assertEqual(commands[0][-2:], ['desk.py', 'schedule'])


if __name__ == '__main__':
    unittest.main()
