from concurrent.futures import Future
from contextlib import ExitStack, nullcontext, redirect_stdout
from functools import partial
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import checker_admission as admission
import lifecycle_runner


GIB = admission.GiB
BOOT = '595bbf8c-7abd-4ac9-bdcf-de2f114995cc'
SETTINGS = {
    'slots': 8,
    'check_memory_bytes': 4 * GIB,
    'check_swap_bytes': GIB,
    'aggregate_memory_bytes': 112 * GIB,
    'aggregate_swap_bytes': 10 * GIB,
    'diagnostic_memory_bytes': 8 * GIB,
    'diagnostic_swap_bytes': GIB,
    'host_reserve_bytes': 16 * GIB,
    'diagnostics_qualified_boot_id': BOOT,
}
HOST = admission.Host(126 * GIB, admission.Resources(112 * GIB, 10 * GIB),
                      admission.Resources(104 * GIB, 9 * GIB))


class CheckerAdmissionTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.path = self.root / 'checkers.json'

    def replace(self, content=None, *, mode=0o600, **fields):
        pending = self.path.with_suffix('.tmp')
        pending.write_text(json.dumps(SETTINGS | fields) if content is None else content)
        pending.chmod(mode)
        pending.replace(self.path)

    def test_bad_initial_and_bad_hotloads_do_not_replace_last_valid_policy(self):
        control = admission.Admission(self.path)
        with patch.object(admission, 'qualify', return_value=HOST):
            self.assertTrue(control.refresh())
            self.assertFalse(control.refresh())
            self.assertIsNone(control.next_resources([]))
            self.replace()
            self.assertFalse(control.refresh())
            high = control.policy
            self.assertEqual(control.state([])['effective_slots'], 8)
            malformed = ({'slots': 9}, {'slots': True}, {'check_memory_bytes': 17 * GIB},
                         {'check_swap_bytes': GIB + 4096}, {'check_swap_bytes': -1},
                         {'check_memory_bytes': GIB + 1}, {'host_reserve_bytes': 15 * GIB})
            for i, invalid in enumerate(malformed):
                with self.subTest(invalid=invalid):
                    self.replace(**invalid)
                    self.assertEqual(control.refresh(), i == 0)
                    self.assertIs(control.policy, high)
            self.replace(mode=0o644)
            self.assertFalse(control.refresh())
            self.path.unlink()
            target = self.root / 'trusted-target'
            target.write_text(json.dumps(SETTINGS))
            target.chmod(0o600)
            self.path.symlink_to(target)
            self.assertFalse(control.refresh())
            self.assertIs(control.policy, high)
            self.replace(slots=2, check_memory_bytes=2 * GIB, check_swap_bytes=0)
            self.assertFalse(control.refresh())
            high_reservations = [(4 * GIB, GIB)] * 3
            self.assertTrue(control.state(high_reservations)['over_limit'])
            self.assertIsNone(control.next_resources(high_reservations))
            self.assertIsNone(control.next_resources(high_reservations[:2]))
            self.assertEqual(control.next_resources(high_reservations[:1]), (2 * GIB, 0))
            self.replace('{"slots":')
            self.assertTrue(control.refresh())
            self.assertFalse(control.refresh())
            self.assertEqual(control.policy.slots, 2)

    def test_diagnostic_reservations_and_host_ram_are_independent_of_swap(self):
        control = admission.Admission(self.path)
        self.replace(aggregate_memory_bytes=16 * GIB, aggregate_swap_bytes=2 * GIB)
        with patch.object(admission, 'qualify', return_value=HOST) as qualify:
            control.refresh()
            self.assertEqual(control.state([])['effective_slots'], 1)
            self.assertIsNone(control.next_resources([(4 * GIB, GIB)]))
            self.replace(aggregate_memory_bytes=16 * GIB, check_swap_bytes=0)
            control.refresh()
            self.assertEqual(control.state([])['effective_slots'], 2)
            self.assertEqual(control.state([(4 * GIB, 0)] * 2)['gate'], 'aggregate-budget')
            self.assertIsNone(control.next_resources([(4 * GIB, 0)] * 2))
            qualify.return_value = admission.Host(25 * GIB, HOST.aggregate, HOST.checker)
            self.replace(aggregate_swap_bytes=100 * GIB)
            control.refresh()
            self.assertEqual(control.state([])['gate'], 'headroom')
            self.assertIsNone(control.next_resources([]))
            qualify.side_effect = ValueError
            control.refresh()
            self.assertEqual(control.state([])['gate'], 'unqualified-host')
            self.assertIsNone(control.next_resources([]))

    def host_files(self, aggregate=HOST.aggregate, checker_caps=HOST.checker):
        proc = self.root / 'proc'
        boot = proc / 'sys/kernel/random/boot_id'
        boot.parent.mkdir(parents=True)
        boot.write_text(BOOT)
        (proc / 'meminfo').write_text(f'MemTotal: {128 * GIB // 1024} kB\nMemAvailable: {126 * GIB // 1024} kB\n')
        cgroup = self.root / 'cgroup'
        uid = os.geteuid()
        group = cgroup / f'user.slice/user-{uid}.slice/user@{uid}.service/pnp.slice/pnp-heavy.slice'
        diagnostic = group / 'pnp-heavy-diagnostics.slice'
        checker = group / 'pnp-heavy-checkers.slice'
        for path, caps in ((group, aggregate), (checker, checker_caps)):
            path.mkdir(parents=True)
            (path / 'memory.max').write_text(str(caps.memory))
            (path / 'memory.swap.max').write_text(str(caps.swap))
        return proc, cgroup, group, checker, diagnostic

    def test_resident_checker_usage_is_not_reserved_twice_against_host_ram(self):
        aggregate = admission.Resources(100 * GIB, 9 * GIB)
        checker_caps = admission.Resources(96 * GIB, 8 * GIB)
        proc, cgroup, _, checker, diagnostic = self.host_files(aggregate, checker_caps)
        diagnostic.mkdir()
        (diagnostic / 'memory.max').write_text(str(4 * GIB))
        (diagnostic / 'memory.swap.max').write_text(str(GIB))
        settings = dict(check_memory_bytes=12 * GIB, aggregate_memory_bytes=aggregate.memory,
                        aggregate_swap_bytes=aggregate.swap, diagnostic_memory_bytes=4 * GIB)
        self.replace(**settings)
        control = admission.Admission(self.path)
        reserved = []
        qualify = admission.qualify

        def sample(outside_gib=12):
            occupied = len(reserved)
            anon = 8 * occupied * GIB
            available = (128 - outside_gib) * GIB - anon
            (proc / 'meminfo').write_text(
                f'MemTotal: {128 * GIB // 1024} kB\nMemAvailable: {available // 1024} kB\n')
            # Cache is already discounted as reclaimable in this MemAvailable estimate.
            (checker / 'memory.stat').write_text(
                f'anon {anon}\nfile {2 * occupied * GIB}\nslab_reclaimable {occupied * GIB}\n')
            control.refresh()

        with patch.object(admission, 'qualify', side_effect=lambda policy: qualify(policy, proc=proc, cgroup=cgroup)):
            for _ in range(7):
                sample()
                resources = control.next_resources(reserved)
                self.assertEqual(resources, (12 * GIB, GIB))
                reserved.append(resources)
            sample(outside_gib=13)
            self.assertEqual(control.state(reserved)['gate'], 'headroom')
            self.assertIsNone(control.next_resources(reserved))
            sample()
            resources = control.next_resources(reserved)
            self.assertEqual(resources, (12 * GIB, GIB))
            reserved.append(resources)
            sample()
            state = control.state(reserved)
            self.assertEqual((state['effective_slots'], state['occupied_slots']), (8, 8))
            self.assertEqual((state['reserved_memory_bytes'], state['reserved_swap_bytes']), (96 * GIB, 8 * GIB))
            self.assertIsNone(control.next_resources(reserved))

            self.replace(**(settings | {'aggregate_memory_bytes': 99 * GIB}))
            sample()
            self.assertTrue(control.state(reserved)['over_limit'])
            self.assertEqual(control.state(reserved)['reserved_memory_bytes'], 96 * GIB)

    def test_host_qualification_needs_matching_boot_and_finite_live_groups(self):
        self.replace()
        policy = admission.load(self.path)
        proc, cgroup, group, _, diagnostic = self.host_files()
        boot = proc / 'sys/kernel/random/boot_id'
        with self.assertRaises(FileNotFoundError):
            admission.qualify(policy, proc=proc, cgroup=cgroup)
        checker_only_fields = {key: value for key, value in SETTINGS.items() if not key.startswith('diagnostic')}
        self.replace(json.dumps(checker_only_fields))
        with self.assertRaisesRegex(ValueError, 'invalid slots'):
            admission.load(self.path, checker_only=True)
        self.replace(json.dumps(checker_only_fields | {'slots': 2}))
        with self.assertRaisesRegex(ValueError, 'unexpected config fields'):
            admission.load(self.path)
        baseline = admission.load(self.path, checker_only=True)
        host = admission.qualify(baseline, proc=proc, cgroup=cgroup)
        self.assertEqual(host, admission.Host(HOST.available, HOST.checker, HOST.checker))
        diagnostic.mkdir()
        (diagnostic / 'memory.max').write_text(str(8 * GIB))
        swap = diagnostic / 'memory.swap.max'
        swap.write_text('max')
        with self.assertRaises(ValueError):
            admission.qualify(policy, proc=proc, cgroup=cgroup)
        swap.write_text(str(2 * GIB))
        with self.assertRaisesRegex(ValueError, 'diagnostic group'):
            admission.qualify(policy, proc=proc, cgroup=cgroup)
        swap.write_text(str(GIB))
        self.assertEqual(admission.qualify(policy, proc=proc, cgroup=cgroup), HOST)
        limit = group / 'memory.max'
        limit.write_text(str(113 * GIB))
        with self.assertRaisesRegex(ValueError, 'host memory bound'):
            admission.qualify(policy, proc=proc, cgroup=cgroup)
        limit.write_text(str(112 * GIB))
        boot.write_text('another boot')
        with self.assertRaisesRegex(ValueError, 'this boot'):
            admission.qualify(policy, proc=proc, cgroup=cgroup)

    def worker_pool(self, jobs, tick, terminal_targets=()):
        pool = Mock()
        pool.submissions = []

        def submit(fn, *args):
            result = Future()
            name = fn.func.__name__ if isinstance(fn, partial) else fn.__name__
            pool.submissions.append((name, args, result))
            return result

        pool.submit.side_effect = submit
        enter = self.patches.enter_context
        enter(patch.object(lifecycle_runner, 'ThreadPoolExecutor', return_value=nullcontext(pool)))
        enter(patch.object(lifecycle_runner, 'time', Mock(sleep=tick)))
        enter(patch.object(lifecycle_runner.desk, '_desk_lock', side_effect=lambda *_: nullcontext()))
        enter(patch.object(lifecycle_runner.desk, 'status', return_value=dict(
            authority='authorized', intake_armed=True, upstream_stop=None)))
        lifecycle = lifecycle_runner.lifecycle
        enter(patch.object(lifecycle, 'jobs', side_effect=lambda *_, **__: list(jobs)))
        enter(patch.object(lifecycle, 'ended_dispatches', return_value=[]))
        enter(patch.object(lifecycle, 'ended_research_checks', return_value=[]))
        enter(patch.object(lifecycle, 'terminal_targets', return_value=terminal_targets))
        return pool

    @staticmethod
    def job(i):
        return dict(run=f'run-{i}', revision=1, source_sha='0' * 64, gap=f'gap-{i}', lease=f'lease-{i}',
                    phase='queued')

    def test_hotloads_keep_original_custody_and_publication_monitor_have_independent_slots(self):
        queued = [self.job(i) for i in range(10)]
        ready = dict(self.job(10), phase='ready')
        jobs = queued + [ready]
        runner = lifecycle_runner.Runner(self.root)
        runner.checker_resources = admission.Admission(self.path)
        steps = 0
        old = (4 * GIB, GIB)
        new = (2 * GIB, 0)

        def tick(_):
            nonlocal steps
            steps += 1
            checks = [(*args, future) for name, args, future in pool.submissions if name == 'verify']
            publishes = [future for name, _, future in pool.submissions if name == '_read_ready']
            if steps == 1:
                self.assertFalse(checks)
                self.assertEqual([name for name, _, _ in pool.submissions], ['terminal_step', '_read_ready'])
                self.replace()
            elif steps == 2:
                self.assertEqual([control.resources for _, control, _ in checks], [old] * 8)
                self.replace(slots=2, check_memory_bytes=2 * GIB, check_swap_bytes=0,
                             aggregate_memory_bytes=20 * GIB, aggregate_swap_bytes=2 * GIB)
            elif steps == 3:
                self.assertEqual(len(checks), 8)
                self.assertFalse(any(control.requested.is_set() for _, control, _ in checks))
                self.replace('not json')
                for job, control, result in checks:
                    jobs.remove(job)
                    control.child_running = job is queued[0]
                    result.set_result(None)
                jobs.remove(ready)
                jobs.append(dict(self.job(11), phase='ready'))
                publishes[0].set_result(None)
            elif steps in (4, 5):
                self.assertEqual([control.resources for _, control, _ in checks], [old] * 8 + [new])
                self.assertEqual(len(publishes), 2)
                self.assertFalse(checks[0][1].requested.is_set())
                if steps == 5:
                    checks[0][1].child_running = False
            else:
                self.assertEqual([control.resources for _, control, _ in checks], [old] * 8 + [new] * 2)
                raise InterruptedError

        pool = self.worker_pool(jobs, tick, [self.job(99)])
        with (patch.object(admission, 'qualify', return_value=HOST),
              redirect_stdout(StringIO()) as output, self.assertRaises(InterruptedError)):
            runner.run()
        lines = output.getvalue().splitlines()
        faults = [line for line in lines if line.startswith('lifecycle checker-resource maintenance fault')]
        self.assertEqual(len(faults), 2)
        prefix = 'lifecycle checker-resource state '
        states = [json.loads(line[len(prefix):]) for line in lines if line.startswith(prefix)]
        self.assertEqual([(s['configured_slots'], s['effective_slots'], s['occupied_slots'],
                           s['over_limit'], s['reserved_memory_bytes'], s['reserved_swap_bytes']) for s in states],
                         [(None, 0, 0, False, 0, 0), (8, 8, 8, False, 32 * GIB, 8 * GIB),
                          (2, 2, 8, True, 32 * GIB, 8 * GIB), (2, 2, 2, False, 6 * GIB, GIB),
                          (2, 2, 2, False, 4 * GIB, 0)])

    def test_unresolved_custody_gates_even_stock_restart_but_not_publication(self):
        ready = dict(self.job(1), phase='ready')
        jobs = [self.job(0), ready]
        attempt = self.root / 'verify/lifecycle/run-0/1/attempt.example'
        attempt.mkdir(parents=True)
        journal = attempt / 'check-unit.json'
        scan_root = self.root / 'verify/lifecycle'
        self.assertEqual(admission.scan_custody(scan_root), (False, {}, set()))
        journal.write_text('{"status":"pending"}')
        self.assertEqual(admission.scan_custody(scan_root), (True, {}, set()))
        pool = self.worker_pool(jobs, Mock(side_effect=InterruptedError))
        with redirect_stdout(StringIO()), self.assertRaises(InterruptedError):
            lifecycle_runner.Runner(self.root).run()
        self.assertEqual([name for name, _, _ in pool.submissions], ['_read_ready'])