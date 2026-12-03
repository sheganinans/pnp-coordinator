import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import checker_unit as unit
from lifecycle_publish import CheckControl


BOOT = '12345678-1234-1234-1234-123456789abc'
SHA = 'c' * 64
MEMORY = 16 * 1024**3
SWAP = 1024**3


class _Client:
    def __init__(self, status=0):
        self.status = status
        self.killed = False

    def poll(self):
        return self.status

    def kill(self):
        self.killed = True
        self.status = -9

    def wait(self):
        return self.status


class _InertManager:
    def __init__(self, case, cgroups, control):
        self.case = case
        self.cgroups = cgroups
        self.control = control
        uid = os.getuid()
        manager_root = Path(f'/user.slice/user-{uid}.slice/user@{uid}.service')
        self.owner = manager_root / 'app.slice' / unit.OWNER
        self.slice_path = manager_root / 'pnp.slice' / 'pnp-heavy.slice' / unit.SLICE
        self.stops = []
        self.collections = []

    def show(self, name, fields):
        if name == unit.OWNER:
            result = {'Id': name, 'LoadState': 'loaded', 'ActiveState': 'active', 'InvocationID': 'a' * 32,
                      'ControlGroup': str(self.owner)}
        elif name == unit.SLICE:
            result = {'Id': name, 'LoadState': 'loaded', 'ActiveState': 'active',
                      'ControlGroup': str(self.slice_path), 'FragmentPath': '/fixture/pnp-heavy-checkers.slice'}
        else:
            assert name == self.name
            result = self.state
        return None if result is None else {k: result[k] for k in fields}

    def launch(self, name, attempt, properties, argv):
        self.name, self.attempt = name, attempt
        self.properties = dict(p.split('=', 1) for p in properties)
        self.argv = argv
        self.record_at_start = self.record()
        assert self.control.child_running
        assert self.record_at_start['status'] == 'pending'
        self.state = {key: '' for key in unit.UNIT_FIELDS}
        self.state.update(Id=name, LoadState='loaded', InvocationID='b' * 32,
                          ControlGroup=str(self.slice_path / name), Transient='yes', Slice=unit.SLICE,
                          Type='exec', RemainAfterExit='yes', Job='', MainPID='0', ControlPID='0')
        for prop in ('Description', 'OOMPolicy', 'KillMode', 'MemoryMax', 'MemorySwapMax', 'ExitType', 'Restart'):
            self.state[prop] = self.properties[prop]
        if self.case == 'unknown start':
            self._unload()
            self.control.requested.set()
            self.client = _Client(None)
            return self.client
        self.cg = self.cgroups / (self.slice_path / name).relative_to('/')
        self.cg.mkdir(parents=True)
        self._populated(self.case in ('cancel', 'ambiguous cleanup'))
        (attempt / '.checker-caps-verified').write_text(f'{MEMORY} {SWAP} 1\n')
        self._write('stdout', b'{"readiness":true}' if self.case != 'oversized' else b'x' * 100)
        self._write('stderr', b'manager fixture diagnostic' if self.case != 'oom' else
                    b'REJECTED (does-not-compile): not a verdict on OOM\n')
        if self.case == 'cancel':
            self.state.update(ActiveState='active', SubState='running', MainPID='999', Result='success',
                              ExecMainCode='0', ExecMainStatus='0')
            self.control.requested.set()
        elif self.case == 'oom':
            self.state.update(ActiveState='failed', SubState='failed', Result='oom-kill',
                              ExecMainCode='2', ExecMainStatus='9')
            self.control.requested.set()  # A concurrent cancellation must not mask proven OOM.
        elif self.case == 'ambiguous cleanup':
            self.state.update(ActiveState='failed', SubState='failed', Result='exit-code',
                              ExecMainCode='1', ExecMainStatus='1')
        else:
            self.state.update(ActiveState='active', SubState='exited', Result='success',
                              ExecMainCode='1', ExecMainStatus='0')
        self.client = _Client()
        return self.client

    def stop(self, name):
        assert name == self.name
        self.stops.append(name)
        assert self.record()['before_stop']['InvocationID'] == 'b' * 32
        if self.case in ('ambiguous cleanup', 'lost optional cleanup'):
            self.state = None
            return False
        self._populated(False)
        if self.case == 'cancel':
            self.state.update(ActiveState='failed', SubState='failed', MainPID='0', Result='signal',
                              ExecMainCode='2', ExecMainStatus='9')
        else:
            self._unload()
        return True

    def collect_failed(self, name):
        assert name == self.name and self.record()['status'] == 'reaped'
        self.collections.append(name)

    def _populated(self, value):
        (self.cg / 'cgroup.events').write_text(f'populated {int(value)}\nfrozen 0\n')

    def _unload(self):
        self.state = dict.fromkeys(unit.UNIT_FIELDS, '') | {
            'Id': self.name, 'LoadState': 'not-found', 'ActiveState': 'inactive', 'MainPID': '0', 'ControlPID': '0'}

    def _write(self, stream, data):
        with (self.attempt / f'.checker-{stream}').open('wb') as f:
            f.write(data)

    def record(self):
        return json.loads((self.attempt / 'check-unit.json').read_bytes())


class CheckerUnit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cgroups = self.root / 'cgroup'
        self.cgroups.mkdir()
        (self.cgroups / 'cgroup.controllers').write_text('memory\n')
        self.attempt = self.root / 'attempt.synthetic'
        self.attempt.mkdir()
        self.lock = self.root / 'verifier.lock'
        self.control = CheckControl()
        self.sandbox = ['/trusted/bwrap', '--unshare-all', '--clearenv', '--', '/trusted/exact$checker', '%literal']
        self.addCleanup(patch.stopall)
        patch.object(unit, 'CGROUP', self.cgroups).start()
        patch.object(unit, '_boot_id', return_value=BOOT).start()

    def manager(self, case):
        fixture = _InertManager(case, self.cgroups, self.control)
        patch.object(unit, '_Manager', return_value=fixture).start()
        patch.object(unit, '_cgroup', return_value=fixture.owner).start()
        return fixture

    def run_unit(self, **kwargs):
        return unit.run(self.sandbox, self.attempt, self.lock, SHA, (MEMORY, SWAP), self.control, '/trusted/env',
                        deadline=1, output_limit=kwargs.get('output_limit', 8192), log_limit=128)

    def test_launcher_keeps_exact_service_and_sandbox_argv(self):
        with (patch.object(unit, '_tool', side_effect=lambda name: Path('/nix/store/fixture/bin') / name),
              patch.object(unit.subprocess, 'Popen', return_value=_Client()) as popen):
            manager = unit._Manager()
            name = f'{unit.UNIT_PREFIX}{"a" * 32}.service'
            manager.launch(name, self.attempt, ('MemoryMax=17179869184', 'MemorySwapMax=0'), self.sandbox)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[0], Path('/nix/store/fixture/bin/systemd-run'))
        self.assertIn('--user', argv)
        self.assertIn('--service-type=exec', argv)
        self.assertIn('--remain-after-exit', argv)
        self.assertIn('--expand-environment=no', argv)
        self.assertIn('--property=MemorySwapMax=0', argv)
        self.assertNotIn('--scope', argv)
        self.assertNotIn('--collect', argv)
        self.assertEqual(argv[-len(self.sandbox):], self.sandbox)
        self.assertEqual(set(popen.call_args.kwargs['env']), {'XDG_RUNTIME_DIR', 'LC_ALL'})

    def test_completion_reaps_exact_service_and_keeps_output(self):
        manager = self.manager('normal')
        self.assertEqual(self.run_unit(), ('exited', 0, b'{"readiness":true}', b'manager fixture diagnostic'))
        self.assertFalse(self.control.child_running)
        self.assertEqual(manager.stops, [manager.name])
        self.assertEqual(manager.collections, [])
        self.assertEqual(manager.properties['MemoryMax'], str(MEMORY))
        self.assertEqual(manager.properties['MemorySwapMax'], str(SWAP))
        self.assertEqual(manager.properties['OOMPolicy'], 'kill')
        self.assertEqual(manager.properties['KillMode'], 'control-group')
        self.assertEqual(manager.properties['RuntimeMaxSec'], '1s')
        self.assertEqual(manager.argv[-len(self.sandbox):], self.sandbox)
        self.assertEqual({k: manager.record()[k] for k in ('status', 'outcome', 'boot_id', 'source_sha256', 'fault')},
                         {'status': 'reaped', 'outcome': 'exited', 'boot_id': BOOT, 'source_sha256': SHA, 'fault': None})

    def test_completed_empty_service_does_not_depend_on_optional_collection(self):
        manager = self.manager('lost optional cleanup')
        self.assertEqual(self.run_unit()[:2], ('exited', 0))
        self.assertEqual(manager.stops, [manager.name])
        self.assertFalse(self.control.child_running)
        self.assertEqual(manager.record()['before_stop']['SubState'], 'exited')
        self.assertIsNone(manager.record()['after_stop'])
        self.assertEqual(manager.record()['status'], 'reaped')

    def test_manager_oom_blocks_even_with_cancellation_and_rejection_text(self):
        manager = self.manager('oom')
        with self.assertRaisesRegex(unit.UnitFault, 'oom-kill; no verdict') as result:
            self.run_unit()
        self.assertIn(b'REJECTED', result.exception.diagnostic)
        self.assertFalse(self.control.child_running)
        self.assertEqual(manager.record()['status'], 'reaped')
        self.assertEqual(manager.record()['outcome'], 'fault')
        self.assertEqual(manager.record()['oom_result']['Result'], 'oom-kill')
        self.assertEqual(manager.record()['source_sha256'], SHA)
        self.assertEqual(manager.collections, [manager.name])
        self.assertFalse(manager.stops)

    def test_operator_cancellation_requires_exact_group_reaping(self):
        manager = self.manager('cancel')
        disposition, code, data, log = self.run_unit()
        self.assertEqual((disposition, code, data), ('cancelled', None, b''))
        self.assertIn(b'no verdict', log)
        self.assertEqual(manager.stops, [manager.name])
        self.assertEqual(manager.record()['after_stop']['ExecMainStatus'], '9')
        self.assertEqual(manager.record()['status'], 'reaped')
        self.assertFalse(self.control.child_running)

    def test_failed_state_with_uncertain_cleanup_keeps_reservation(self):
        manager = self.manager('ambiguous cleanup')
        with self.assertRaisesRegex(unit.UnitFault, 'whole service reaping is unproved'):
            self.run_unit()
        self.assertTrue(self.control.child_running)
        self.assertEqual(manager.stops, [manager.name])
        self.assertFalse(manager.collections)
        record = manager.record()
        self.assertEqual(record['status'], 'pending')
        self.assertEqual(record['before_stop']['Result'], 'exit-code')
        self.assertEqual(record['source_sha256'], SHA)
        self.assertEqual(record['cgroup'], str(manager.slice_path / manager.name))
        self.assertIsNone(record['after_stop'])

    def test_killing_unacknowledged_client_is_not_reaping_the_service(self):
        manager = self.manager('unknown start')
        with self.assertRaisesRegex(unit.UnitFault, 'reservation retained'):
            self.run_unit()
        self.assertTrue(manager.client.killed)
        self.assertTrue(self.control.child_running)
        self.assertEqual(manager.record()['status'], 'pending')
        self.assertFalse(manager.stops)

    def test_oversized_stream_is_bounded_fault_not_verdict(self):
        manager = self.manager('oversized')
        with self.assertRaisesRegex(unit.UnitFault, 'oversized response'):
            self.run_unit(output_limit=32)
        self.assertEqual(manager.record()['outcome'], 'fault')
        self.assertFalse(self.control.child_running)

    def test_gate_never_executes_without_effective_caps_and_verifier_lock(self):
        group = Path('/fixtures/check.service')
        cgroup = self.cgroups / group.relative_to('/')
        cgroup.mkdir(parents=True)
        marker = self.attempt / '.checker-caps-verified'
        sandbox = [sys.executable, '-c', 'import sys; sys.exit(0)']
        pid = os.getpid()
        args = (group, str(MEMORY), '0', marker, self.lock, pid, unit._pid_start(pid), sandbox)
        (cgroup / 'memory.max').write_text(f'{MEMORY}\n')
        (cgroup / 'memory.swap.max').write_text('max\n')
        (cgroup / 'memory.oom.group').write_text('1\n')
        with patch.object(unit, '_cgroup', return_value=group):
            with patch.object(unit.subprocess, 'Popen') as start:
                with self.assertRaisesRegex(unit.UnitFault, 'wrong effective checker limits'):
                    unit._gate(*args)
                start.assert_not_called()
                self.assertFalse(marker.exists())
            (cgroup / 'memory.swap.max').write_text('0\n')
            real_start = subprocess.Popen

            def start_checked(argv, *, env, close_fds):
                self.assertEqual(argv, sandbox)
                self.assertEqual(env, {})
                self.assertTrue(close_fds)
                self.assertEqual(marker.read_text(), f'{MEMORY} 0 1\n')
                with self.lock.open('ab') as other:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return real_start(argv, env=env, close_fds=close_fds)

            with patch.object(unit.subprocess, 'Popen', side_effect=start_checked) as start:
                self.assertEqual(unit._gate(*args), 0)
                start.assert_called_once()


if __name__ == '__main__':
    unittest.main()
