import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import lean_budget


MIB = 1024 * 1024
POLICY = {
    'trusted': {'memory_max_bytes': 64 * MIB, 'swap_max_bytes': 0},
    'diagnostic': {'memory_max_bytes': 96 * MIB, 'swap_max_bytes': None},
}
COMMAND = '''
import os, pathlib, subprocess, sys, time
p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
marker = pathlib.Path(sys.argv[1])
temporary = marker.with_suffix('.tmp')
temporary.write_text(f'{os.getpid()} {p.pid} {os.getppid()}')
temporary.replace(marker)
time.sleep(30)
'''


class WorkFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.policy = self.work / 'lean-resources.json'
        self.policy.write_text(json.dumps(POLICY))
        self.report = self.work / 'report.json'

    def read_report(self):
        return json.loads(self.report.read_text())


class LeanBudgetTests(WorkFixture):
    def test_removal_does_not_fall_back_after_opt_in(self):
        self.assertTrue(lean_budget.enabled(self.work))
        self.policy.unlink()
        self.assertFalse(lean_budget.enabled(self.work))
        with patch.object(lean_budget, '_launch') as launch:
            with self.assertRaises(lean_budget.BudgetError):
                lean_budget.run(self.work, ['true'], kind='trusted', report=self.report)
            argv = ['lean_budget.py', '--work', str(self.work), '--kind', 'diagnostic', '--', 'true']
            with patch.object(sys, 'argv', argv), contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(lean_budget.main(), 125)
            self.assertIn('requires', stderr.getvalue())
        launch.assert_not_called()

    def test_malformed_policy_is_an_infrastructure_failure(self):
        good = POLICY['diagnostic']
        bad = ['{', 'null', '[]', '{"trusted": {}, "trusted": {}}']
        for budget in ({'memory_max_bytes': 1},
                       {**good, 'memory_max_bytes': 0}, {**good, 'memory_max_bytes': True},
                       {**good, 'memory_max_bytes': '1'}, {**good, 'memory_max_bytes': 1.0},
                       {**good, 'swap_max_bytes': -1}, {**good, 'unknown': 1}):
            bad.append(json.dumps({**POLICY, 'diagnostic': budget}))
        for text in bad:
            with self.subTest(text=text):
                self.policy.write_text(text)
                with self.assertRaises(lean_budget.BudgetError):
                    lean_budget.enabled(self.work)
        self.policy.unlink()
        self.policy.symlink_to(self.work / 'unavailable')
        with self.assertRaises(lean_budget.BudgetError):
            lean_budget.enabled(self.work)

    def test_expired_wall_deadline_does_not_launch(self):
        with patch.object(lean_budget, '_launch') as launch:
            self.assertIsNone(lean_budget.run(self.work, ['true'], kind='trusted', report=self.report,
                                              deadline=time.monotonic() - 1))
        launch.assert_not_called()
        report = self.read_report()
        self.assertEqual(report['outcome'], 'wall-timeout')
        self.assertIsNone(report['memory_peak_bytes'])
        self.assertIsNone(report['returncode'])
        self.assertEqual(stat.S_IMODE(self.report.stat().st_mode), 0o600)

    def test_setup_failure_is_not_a_compiler_error(self):
        with patch.object(lean_budget, '_launch', side_effect=OSError('delegation unavailable')):
            with self.assertRaisesRegex(lean_budget.BudgetError, 'delegation unavailable'):
                lean_budget.run(self.work, ['true'], kind='trusted', report=self.report)
        self.assertEqual(self.read_report()['outcome'], 'infrastructure-error')

    def test_diagnostic_cli_archives_unique_reports_and_inherits_environment(self):
        def launch(plan, **_kwargs):
            self.assertEqual(plan['env']['LEAN_TEST_DIAGNOSTIC_ENV'], 'original')
            self.assertEqual(plan['argv'], ['lake', 'literal-${HOME}'])
            return {**lean_budget._report(plan), 'outcome': 'exited', 'returncode': 2}, False

        argv = ['lean_budget.py', '--work', str(self.work), '--kind', 'diagnostic',
                '--', 'lake', 'literal-${HOME}']
        with (
            patch.object(sys, 'argv', argv),
            patch.dict(os.environ, LEAN_TEST_DIAGNOSTIC_ENV='original'),
            patch.object(lean_budget, '_launch', side_effect=launch),
        ):
            self.assertEqual(lean_budget.main(), 2)
            self.assertEqual(lean_budget.main(), 2)
        reports = list((self.work / 'lean-diagnostics').glob('build-*.json'))
        self.assertEqual(len(reports), 2)
        for path in reports:
            self.assertEqual(json.loads(path.read_text())['kind'], 'diagnostic')
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_final_kernel_oom_events_override_exit_and_wall_timeout(self):
        for observed in ('exited', 'wall-timeout'):
            with (
                self.subTest(observed=observed),
                patch.object(lean_budget, '_stop_reason', side_effect=[None, None if observed == 'exited' else observed]),
                patch.object(lean_budget, '_spawn', return_value=(42, None)),
                patch.object(lean_budget, '_reap', return_value=1 if observed == 'exited' else None),
                patch.object(lean_budget, '_memory_events', return_value={'oom': 0, 'oom_kill': 0}),
                patch.object(lean_budget, '_drain', return_value=-9) as drain,
                patch.object(lean_budget, '_measure', return_value={'memory_events': {'oom_kill': 1}}),
            ):
                report = {'returncode': None}
                self.assertEqual(lean_budget._watch(self.work, None, None, {'deadline': None},
                                                     lambda: None, report), 'oom')
                drain.assert_called_once()
                self.assertEqual(report['returncode'], -9)

    def test_slow_drain_preserves_kernel_oom_evidence_but_remains_infrastructure_error(self):
        events = {'oom': 0, 'oom_kill': 6, 'oom_group_kill': 1}
        (self.work / 'memory.events').write_text(''.join(f'{k} {v}\n' for k, v in events.items()))
        peak = self.work / 'memory.peak'
        (self.work / 'memory.swap.peak').write_text('1024\n')
        for counters_survive in (True, False):
            with self.subTest(counters_survive=counters_survive):
                peak.write_text('4096\n')

                def slow_drain(*_args):
                    if not counters_survive:
                        peak.unlink()
                    raise lean_budget.BudgetError('failed to drain the Lean build cgroup')

                with (
                    patch.object(lean_budget, '_stop_reason', return_value=None),
                    patch.object(lean_budget, '_spawn', return_value=(42, None)),
                    patch.object(lean_budget, '_reap', return_value=None),
                    patch.object(lean_budget, '_drain', side_effect=slow_drain),
                    self.assertRaisesRegex(lean_budget.BudgetError, 'failed to drain the Lean build cgroup'),
                ):
                    report = {'returncode': None, 'memory_peak_bytes': None}
                    lean_budget._watch(self.work, None, None, {'deadline': None}, lambda: None, report)
                self.assertEqual(report['memory_events'], events)
                self.assertEqual(report['memory_peak_bytes'], 4096 if counters_survive else None)

    def test_only_kernel_kills_are_oom_faults(self):
        for name in ('memory.peak', 'memory.swap.peak'):
            (self.work / name).write_text('1234\n')
        events = self.work / 'memory.events'
        events.write_text('max 12\noom 0\noom_kill 0\n')
        self.assertEqual(lean_budget._measure(self.work), {
            'memory_peak_bytes': 1234, 'memory_swap_peak_bytes': 1234,
            'memory_events': {'max': 12, 'oom': 0, 'oom_kill': 0},
        })
        self.assertFalse(lean_budget._oom(lean_budget._memory_events(self.work)))
        events.write_text('max 12\noom 1\noom_kill 0\n')
        self.assertFalse(lean_budget._oom(lean_budget._memory_events(self.work)))
        events.write_text('max 12\noom 1\noom_kill 0\noom_group_kill 1\n')
        self.assertTrue(lean_budget._oom(lean_budget._memory_events(self.work)))
        events.write_text('max 12\n')
        with self.assertRaises(lean_budget.BudgetError):
            lean_budget._memory_events(self.work)


@unittest.skipUnless(sys.platform == 'linux' and os.environ.get('PNP_TEST_SYSTEMD_LEAN') == '1',
                     'set PNP_TEST_SYSTEMD_LEAN=1 on a delegated systemd user manager')
class LeanScopeTests(WorkFixture):
    def test_empty_environment_and_kernel_peaks(self):
        with tempfile.TemporaryFile() as output:
            env_tool = shutil.which('env')
            self.assertIsNotNone(env_tool)
            self.assertEqual(lean_budget.run(self.work, [env_tool], kind='trusted', report=self.report,
                                             env={}, stdout=output), 0)
            output.seek(0)
            self.assertEqual(output.read(), b'')
        report = self.read_report()
        self.assertEqual(report['outcome'], 'exited')
        self.assertGreater(report['memory_peak_bytes'], 0)
        self.assertEqual(report['memory_swap_peak_bytes'], 0)
        self.assertEqual(report['memory_events']['oom_kill'], 0)

    def test_compiler_output_is_not_oom_evidence(self):
        script = 'import sys; print("out of memory", file=sys.stderr); sys.exit(1)'
        with tempfile.TemporaryFile() as output:
            code = lean_budget.run(self.work, [sys.executable, '-c', script], cwd=self.work,
                                   kind='trusted', report=self.report, stderr=output)
            output.seek(0)
            self.assertEqual(output.read(), b'out of memory\n')
        self.assertEqual(code, 1)
        self.assertEqual(self.read_report()['outcome'], 'exited')

    def test_real_kernel_oom_beats_child_signal(self):
        script = 'm = bytearray(128 << 20)\nfor i in range(0, len(m), 4096): m[i] = 1'
        with self.assertRaises(lean_budget.ResourceFault):
            lean_budget.run(self.work, [sys.executable, '-c', script], kind='trusted', report=self.report,
                            deadline=time.monotonic() + 10)
        report = self.read_report()
        self.assertEqual(report['outcome'], 'oom')
        self.assertGreater(report['memory_events']['oom_kill'], 0)
        self.assertEqual(report['memory_swap_peak_bytes'], 0)

    @staticmethod
    def _gone(pid):
        try:
            return any(line.startswith('State:\tZ') for line in Path(f'/proc/{pid}/status').read_text().splitlines())
        except FileNotFoundError:
            return True

    def test_wall_timeout_drains_even_a_detached_descendant(self):
        marker = self.work / 'pids'
        self.assertIsNone(lean_budget.run(self.work, [sys.executable, '-c', COMMAND, marker],
                                          kind='trusted', report=self.report, deadline=time.monotonic() + 3))
        pids = tuple(map(int, marker.read_text().split()))[:2]
        self.assertTrue(all(self._gone(pid) for pid in pids))
        self.assertEqual(self.read_report()['outcome'], 'wall-timeout')

    def test_diagnostic_cancellation_and_abrupt_caller_death_drain(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(signal=sig):
                marker = self.work / f'pids-{sig}'
                cli = [sys.executable, lean_budget.__file__, '--work', self.work, '--kind', 'diagnostic',
                       '--report', self.report, '--', sys.executable, '-c', COMMAND, marker]
                lock = self.work / 'verifier.lock'
                parent = subprocess.Popen(
                    ['bash', '-ec', 'exec 9>>\"$1\"; flock -s 9; shift; exec \"$@\"', 'budget-test', lock, *cli],
                    stdin=subprocess.DEVNULL,
                )
                try:
                    end = time.monotonic() + 10
                    while not marker.exists() and parent.poll() is None and time.monotonic() < end:
                        time.sleep(0.05)
                    child, descendant, supervisor = map(int, marker.read_text().split())
                    pids = (child, descendant)
                    self.assertTrue(os.path.samestat(lock.stat(), Path(f'/proc/{supervisor}/fd/9').stat()))
                    parent.send_signal(sig)
                    self.assertEqual(parent.wait(timeout=10), -sig if sig == signal.SIGKILL else 128 + sig)
                    end = time.monotonic() + 5
                    while not all(self._gone(pid) for pid in pids) and time.monotonic() < end:
                        time.sleep(0.05)
                    self.assertTrue(all(self._gone(pid) for pid in pids))
                    if sig == signal.SIGTERM:
                        self.assertEqual(self.read_report()['outcome'], 'cancelled')
                finally:
                    if parent.poll() is None:
                        parent.terminate()
                        parent.wait(timeout=15)


if __name__ == '__main__':
    unittest.main()
