"""Offline fixtures for boot setup; no fixture contacts a user manager or starts a worker."""
from contextlib import closing
import fcntl
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import ec2_boot as boot


BOOT = '12345678-1234-1234-1234-123456789abc'
OLD_BOOT = '00000000-0000-0000-0000-000000000000'
SESSION = '2026-11-29T19-50-33-878Z_01a228db-f696-76b8-8358-f2a36783170f.jsonl'
ARCHIVE = '/mnt/pnp-ops-volumes/vol-0fe9571d88988d36b'
ARCHIVE_UUID = '33904399-2c61-4037-a287-1fc671d9e8b8'
SAMPLE_MOUNTS = ['/mnt/required', '/mnt/pnp-workspace-archive']


class BootSupervisionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(boot, 'ROOT', self.root))
        self.work = self.root / '.workdir'
        self.work.mkdir()
        self.state = self.root / 'live-state'
        self.state.mkdir()
        self.directory = self.root / 'config/systemd/user'
        self.runtime = self.root / 'runtime'
        self.enterContext(patch.object(boot, 'RUNTIME_DIR', self.runtime))
        self.enterContext(patch.object(boot, 'manager_directory', return_value=self.directory))
        self.enterContext(patch.object(boot, 'state_directory', return_value=self.state))
        self.stage = self.state / boot.STAGE
        self.unit_paths = [self.directory, boot.runtime_units(), self.runtime / 'systemd/transient']
        self.profile = {'version': 2, 'staged_boot_id': OLD_BOOT, 'root': str(self.root), 'state': str(self.state),
                        'session': str(self.state / 'sessions-live' / SESSION),
                        'session_location': str(self.state / 'sessions-live' / SESSION),
                        'mounts': {'/': 'root-id', '/mnt/required': 'required-id'},
                        'environment': {'PATH': '/test', 'OMP_PROFILE': 'pnp-live'},
                        'prune_storage': boot.prune_storage(f'{ARCHIVE}={ARCHIVE_UUID}', SAMPLE_MOUNTS)}

    @staticmethod
    def private(path, value):
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def test_same_worker_ids_ordered_without_optional_or_retired_roles(self):
        files = boot.render(self.profile, self.directory)
        units = ['pnp-ec2-' + x + '.service' for x in ('desk', 'dispatch', 'lifecycle', 'repair', 'policy', 'prune', 'main')]
        self.assertEqual(set(files), {boot.PROFILE, boot.GATE, boot.TARGET, str(boot.BOOT_CHECKER),
                                      str(boot.BOOT_PRUNE), *units})
        self.assertIn('Wants=' + ' '.join(units), files[boot.TARGET].decode())
        self.assertIn('Type=oneshot', files[boot.GATE].decode())
        self.assertIn(f'TimeoutStartSec={boot.GATE_TIMEOUT_SEC}s', files[boot.GATE].decode())
        self.assertNotIn('Restart=', files[boot.GATE].decode())
        self.assertIn('Requires=' + boot.GATE + '\nAfter=' + boot.GATE + '\n', files[units[0]].decode())
        self.assertIn('After=' + boot.GATE + ' ' + units[0], files[units[1]].decode())
        lifecycle = files[units[2]].decode()
        self.assertIn('After=' + boot.GATE + ' ' + units[1] + ' ' + ' '.join(boot.SLICES), lifecycle)
        self.assertIn('Requires=' + boot.GATE + ' ' + ' '.join(boot.SLICES), lifecycle)
        for directive in ('KillMode=mixed', 'KillSignal=SIGINT', 'SendSIGKILL=no', 'TimeoutStopSec=infinity',
                          'SuccessExitStatus=130', 'ExecCondition='):
            self.assertIn(directive, lifecycle)
        override = files[str(boot.BOOT_CHECKER)].decode()
        self.assertEqual(len(override.splitlines()), 3)
        self.assertTrue(override.startswith('[Service]\nExecStart=\nExecStart='))
        self.assertTrue(override.rstrip().endswith('"lifecycle"'))
        main = files[boot.MAIN].decode()
        self.assertIn('After=' + boot.GATE + ' ' + ' '.join(units[:2]) + '\n', main)
        self.assertIn('Requires=' + boot.GATE + '\n', main)
        self.assertIn('ExecCondition=', main)
        self.assertRegex(main, r'ExecStartPre=.*"check-main-runtime"')
        self.assertEqual(boot.worker_command(self.profile, 'desk')[-2:], ['schedule', '--proof-default'])
        self.assertEqual(boot.worker_command(self.profile, 'lifecycle')[-2:],
                         ['--checker-resource-config', str(self.state / 'checker-resources.json')])

    def test_prune_only_archive_is_never_looked_up_by_proof_mount_gate(self):
        self.assertEqual(boot.worker_command(self.profile, 'prune')[4:],
                         ['watch', '--storage-mount', ARCHIVE, '--storage-uuid', ARCHIVE_UUID,
                          '--sample-mount', SAMPLE_MOUNTS[0], '--sample-mount', SAMPLE_MOUNTS[1]])

        def mounted(*args, **_):
            return self.profile['mounts'][args[-1]]

        with patch.object(boot, 'capture', side_effect=mounted):
            boot.verify_mounts(self.profile)
        with self.assertRaisesRegex(boot.BootError, 'must not gate the proof cohort'):
            boot.make_profile(self.profile['session'], ['/=root-id', f'{ARCHIVE}={ARCHIVE_UUID}'],
                              f'{ARCHIVE}={ARCHIVE_UUID}', SAMPLE_MOUNTS)
        with self.assertRaisesRegex(boot.BootError, 'prune root UUID must match'):
            boot.make_profile(self.profile['session'], ['/=root-id'], '/=other-id', [])
        root_prune = self.profile | {'prune_storage': boot.prune_storage('/=root-id', [])}
        self.assertEqual(boot.worker_command(root_prune, 'prune')[-2:], ['--storage-root-uuid', 'root-id'])
        with self.assertRaisesRegex(boot.BootError, 'distinct absolute'):
            boot.prune_storage(f'{ARCHIVE}={ARCHIVE_UUID}', [SAMPLE_MOUNTS[0]] * 2)

    def test_exact_session_allows_existing_title_header_and_normal_transcript_updates(self):
        selected = Path(self.profile['session'])
        selected.parent.mkdir()
        selected.write_text('{"type":"title","title":"Main"}\n')
        newer = selected.parent / ('9999' + SESSION[4:])
        newer.write_text('{"type":"title","title":"Different session"}\n')
        expected = str(selected)
        self.assertEqual(boot.session_location(self.state, selected), expected)
        selected.write_text('{"type":"title","title":"Main resumed"}\n')
        self.assertEqual(boot.session_location(self.state, selected), expected)
        selected.unlink()
        selected.symlink_to(newer)
        with self.assertRaises(OSError):
            boot.session_location(self.state, selected)
        selected.unlink()
        with self.assertRaises(FileNotFoundError):
            boot.session_location(self.state, selected)

    def test_missing_prerequisite_and_existing_pause_never_initialize_or_mutate(self):
        def mounted(*args, **_):
            return self.profile['mounts'][args[-1]]

        with patch.object(boot, 'capture', return_value='wrong-uuid'):
            with self.assertRaisesRegex(boot.BootError, 'required filesystem /'):
                boot.verify_existing_state(self.profile)
        with patch.object(boot, 'capture', side_effect=mounted):
            with self.assertRaisesRegex(boot.BootError, 'no handoff authority'):
                boot.verify_existing_state(self.profile)
            self.private(self.work / 'authority.json', {'handle': boot.desk.HANDLE, 'not_before': 0,
                                                        'handoff': 'existing', 'retired': []})
            with self.assertRaises(FileNotFoundError):
                boot.verify_existing_state(self.profile)
            self.assertFalse((self.work / 'desk').exists())
            directory = self.work / 'desk'
            directory.mkdir(mode=0o700)
            journal = directory / 'state.sqlite3'
            with closing(sqlite3.connect(journal)) as db:
                db.executescript('''
                    CREATE TABLE intake (armed INTEGER);
                    INSERT INTO intake VALUES (0);
                    CREATE TABLE intake_drain (id INTEGER);
                    INSERT INTO intake_drain VALUES (1);
                    CREATE TABLE upstream_stop (sha TEXT);
                    INSERT INTO upstream_stop VALUES ('latched');
                    CREATE TABLE request (effect TEXT);
                    INSERT INTO request VALUES ('uncertain');
                ''')
            journal.chmod(0o600)
            before = journal.read_bytes()
            boot.verify_existing_state(self.profile)
            self.assertEqual(journal.read_bytes(), before)
            self.assertEqual(list(directory.iterdir()), [journal])

    def test_late_mount_rechecks_the_exact_uuid_and_only_then_checks_state(self):
        def mounted(*args, **_):
            if args[-1] == '/mnt/required' and not clock.sleep.called:
                raise boot.BootError('mountpoint not found')
            return self.profile['mounts'][args[-1]]

        with patch.object(boot, 'capture', side_effect=mounted) as probe, patch.object(boot, 'time') as clock:
            clock.monotonic.return_value = 0
            self.private(self.work / 'authority.json', {'handle': boot.desk.HANDLE, 'not_before': 0,
                                                        'handoff': 'existing', 'retired': []})
            directory = self.work / 'desk'
            directory.mkdir(mode=0o700)
            self.assertFalse((directory / 'state.sqlite3').exists())
            with self.assertRaises(FileNotFoundError):
                boot.verify_existing_state(self.profile, wait=True)
            clock.sleep.assert_called_once_with(boot.MOUNT_POLL_SEC)
            self.assertEqual([call.args[-1] for call in probe.call_args_list],
                             ['/', '/mnt/required', '/', '/mnt/required'])
            self.assertEqual(list(directory.iterdir()), [])

    def test_mount_deadline_and_wrong_uuid_do_not_retry_state_checks(self):
        with patch.object(boot, 'capture', side_effect=boot.BootError('no such mount')), \
                patch.object(boot, 'time') as clock, patch.object(boot.desk, 'authority') as authority:
            clock.monotonic.side_effect = [0, boot.MOUNT_WAIT_SEC - 1, boot.MOUNT_WAIT_SEC]
            with self.assertRaisesRegex(boot.BootError, 'boot mount wait expired'):
                boot.verify_existing_state(self.profile, wait=True)
            clock.sleep.assert_called_once_with(1)
            authority.assert_not_called()
        with patch.object(boot, 'capture', return_value='wrong-uuid'), \
                patch.object(boot.time, 'sleep') as sleep, patch.object(boot.desk, 'authority') as authority:
            with self.assertRaisesRegex(boot.BootError, 'wrong UUID'):
                boot.verify_existing_state(self.profile, wait=True)
            sleep.assert_not_called()
            authority.assert_not_called()

    def test_desk_checks_state_before_it_can_exec_the_scheduler(self):
        with patch.dict('os.environ'), patch.object(boot.os, 'chdir'), patch.object(boot, 'boot_id', return_value=BOOT), \
                patch.object(boot, 'verify_existing_state', side_effect=FileNotFoundError), \
                patch.object(boot.os, 'execv') as execute:
            with self.assertRaisesRegex(boot.BootError, 'require approval'):
                boot.unit_action('desk', self.profile)
            with self.assertRaises(FileNotFoundError):
                boot.unit_action('desk', self.profile | {'activated_boot_id': BOOT})
            execute.assert_not_called()


    def test_real_owner_lock_skips_a_second_main_without_creating_or_replacing_lock(self):
        path = self.work / 'native-dispatch.owner.lock'
        self.assertFalse(boot.native_owner_busy())
        self.assertFalse(path.exists())
        with path.open('wb') as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(boot.native_owner_busy())
            with patch.dict('os.environ'), patch.object(boot.os, 'chdir'), \
                    patch.object(boot, 'boot_id', return_value=BOOT):
                self.assertEqual(boot.unit_action('check-main-lock', self.profile | {'activated_boot_id': BOOT}), 1)
        self.assertFalse(boot.native_owner_busy())
        self.assertTrue(path.exists())

    def test_main_checks_prerequisites_before_creating_the_terminal(self):
        socket = self.root / 'pnp-live/tmux'
        pid = self.root / 'missing-runtime/server.pid'
        with patch.object(boot, 'SOCKET', socket), patch.object(boot, 'PID_FILE', pid), \
                patch.object(boot, 'capture') as capture:
            with self.assertRaises(FileNotFoundError):
                boot.start_main(self.profile)
            capture.assert_not_called()
            self.assertFalse(socket.parent.exists())
            socket.parent.mkdir(mode=0o700)
            socket.touch()
            with self.assertRaisesRegex(boot.BootError, 'socket already exists'):
                boot.start_main(self.profile)
            capture.assert_not_called()

    def test_legacy_checker_dropin_preserved_and_only_exact_directives_are_accepted(self):
        files = boot.render(self.profile, boot.runtime_units())
        approved = self.directory / boot.LEGACY_CHECKER
        approved.parent.mkdir(parents=True)
        config = self.state / 'checker-resources.json'
        content = ('[Service]\nExecStart=\n'
                   f'ExecStart={boot.python(self.profile)} -u lifecycle_runner.py run --checker-resource-config {config}\n'
                   'Restart=on-failure\nKillMode=mixed\nKillSignal=SIGINT\nTimeoutStopSec=infinity\n')
        approved.write_text(content)
        boot.verify_legacy_checker(approved, self.profile)
        boot.publish(self.stage, files)
        boot.verify_manager(self.unit_paths, files, self.profile)
        self.assertFalse((self.directory / boot.BOOT_CHECKER).exists())
        boot.remove_bundle(self.stage, files)
        self.assertEqual(approved.read_text(), content)
        for incompatible in (content + 'ExecCondition=\n', content.replace('KillMode=mixed', 'KillMode=control-group'),
                             content.replace(str(config), '/unapproved/config')):
            with self.subTest(incompatible=incompatible):
                approved.write_text(incompatible)
                with self.assertRaisesRegex(boot.BootError, 'legacy checker override differs'):
                    boot.verify_legacy_checker(approved, self.profile)

    def test_approved_environment_captures_only_its_worker_paths(self):
        target = self.root / 'underlying-python'
        target.touch(mode=0o700)
        venv = self.root / 'venv-python'
        venv.symlink_to(target)
        index = self.root / 'publication-index'
        self.private(index, {})

        def dropin(relative, variable, path):
            file = self.directory / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(f'[Service]\nEnvironment={variable}={path}\n')
            return file

        solver = dropin(boot.QUALIFIED_PYSAT, boot.PYSAT, venv)
        dropin(boot.PUBLICATION_DROPINS[0], boot.PUBLICATION_INDEX, index)
        with self.assertRaisesRegex(boot.BootError, 'in both dispatch and lifecycle'):
            boot.approved_environment(self.directory, {})
        lifecycle = dropin(boot.PUBLICATION_DROPINS[1], boot.PUBLICATION_INDEX, index)
        selected = boot.approved_environment(self.directory, {})
        self.assertEqual(selected, {boot.PYSAT: str(venv), boot.PUBLICATION_INDEX: str(index)})
        self.profile['environment'].update(selected)
        self.assertEqual(boot.worker_env(self.profile, 'dispatch')[boot.PYSAT], str(venv))
        self.assertEqual(boot.worker_env(self.profile, 'lifecycle')[boot.PUBLICATION_INDEX], str(index))
        self.assertNotIn(boot.PYSAT, boot.worker_env(self.profile, 'lifecycle'))
        self.assertNotIn(boot.PUBLICATION_INDEX, boot.worker_env(self.profile, 'main'))
        with self.assertRaisesRegex(boot.BootError, 'disagrees'):
            boot.approved_environment(self.directory, {boot.PYSAT: str(target)})
        original = lifecycle.read_text()
        lifecycle.write_text(original.replace(str(index), str(target)))
        with self.assertRaisesRegex(boot.BootError, 'same approved own-publication index'):
            boot.approved_environment(self.directory, {})
        lifecycle.write_text(original)
        solver.write_text(solver.read_text() + 'ExecStart=\n')
        with self.assertRaisesRegex(boot.BootError, 'expected only the approved PNP_PYSAT_PYTHON assignment'):
            boot.approved_environment(self.directory, {})

    def test_stage_and_rollback_only_touch_matching_offline_files(self):
        files = boot.render(self.profile, boot.runtime_units())
        self.stage.mkdir()
        previous = self.stage / 'pnp-ec2-desk.service'
        previous.write_text('unrelated unit')
        with self.assertRaisesRegex(boot.BootError, 'refusing to replace previous boot file'):
            boot.publish(self.stage, files)
        self.assertEqual(previous.read_text(), 'unrelated unit')
        self.assertFalse((self.stage / boot.PROFILE).exists())
        unrelated = previous.rename(self.stage / 'preserve-me')
        unit_path = ' '.join(map(str, self.unit_paths))
        with patch.object(boot, 'ctl', return_value=unit_path) as ctl, \
                patch.object(boot, 'make_profile', return_value=self.profile), \
                patch.object(boot, 'verify_existing_state'), patch.object(boot, 'verify_native'), \
                patch.object(boot, 'verify_checker_runtime') as checkers:
            for _ in range(2):
                with patch.object(sys, 'argv', ['ec2_boot.py', 'boot-stage', self.profile['session'],
                                                '--mount', '/=root-id', '--prune-storage', '/=root-id']):
                    self.assertEqual(boot.main(), 0)
            self.assertFalse(boot.runtime_units().exists())
            self.assertFalse(self.directory.exists())
            boot.validate_targets(self.stage, files, complete=True)
            with patch.object(sys, 'argv', ['ec2_boot.py', 'boot-rollback']):
                self.assertEqual(boot.main(), 0)
                self.assertEqual(boot.main(), 0)
            self.assertEqual([call.args for call in ctl.call_args_list],
                             [('show', '--property=UnitPath', '--value')] * 4)
            checkers.assert_not_called()
        self.assertEqual([path for path in self.stage.rglob('*') if path.is_file()], [unrelated])
        self.assertEqual(unrelated.read_text(), 'unrelated unit')

    def test_stage_rejects_unit_paths_and_symlink_aliases(self):
        self.directory.mkdir(parents=True)
        alias = self.root / 'alias'
        alias.symlink_to(self.directory, target_is_directory=True)
        for path in (alias, alias / 'child', self.directory.parent):
            with self.assertRaisesRegex(boot.BootError, 'overlaps the active unit path'):
                boot.verify_staging(path, self.unit_paths)

    def test_installed_trigger_owns_only_its_files_and_activates_after_a_boot_change(self):
        staged_profile = self.stage / boot.PROFILE
        trigger = self.directory / boot.TRIGGER
        enabled = self.directory / 'default.target.wants' / boot.TRIGGER
        args = ['ec2_boot.py', 'boot-install', self.profile['session'],
                '--mount', '/=root-id', '--prune-storage', '/=root-id']
        with patch.object(sys, 'argv', args), patch.object(boot, 'manager_paths', return_value=self.unit_paths), \
                patch.object(boot, 'make_profile', return_value=self.profile), \
                patch.object(boot, 'verify_existing_state'), patch.object(boot, 'verify_native'), \
                patch.object(boot, 'capture', return_value='yes'), patch.object(boot, 'ctl') as ctl:
            self.assertEqual(boot.main(), 0)
            self.assertEqual(boot.main(), 0)
            ctl.assert_not_called()
        self.assertEqual(enabled.readlink(), Path('..') / boot.TRIGGER)
        self.assertEqual(trigger.read_bytes(), boot.render_trigger(self.profile, staged_profile))
        self.assertFalse(boot.runtime_units().exists())
        self.assertFalse((self.directory / boot.BOOT_CHECKER).exists())
        with patch.object(boot, 'boot_id', return_value=OLD_BOOT), patch.object(boot, 'activate') as activate:
            self.assertEqual(boot.next_boot('check-next-boot', staged_profile), 1)
            with self.assertRaisesRegex(boot.BootError, 'boot that staged'):
                boot.next_boot('activate-next-boot', staged_profile)
            activate.assert_not_called()
        with patch.object(boot, 'boot_id', return_value=BOOT), patch.dict('os.environ'), \
                patch.object(boot, 'manager_paths', return_value=self.unit_paths), patch.object(boot, 'activate') as activate:
            self.assertEqual(boot.next_boot('check-next-boot', staged_profile), 0)
            self.assertEqual(boot.next_boot('activate-next-boot', staged_profile), 0)
            activate.assert_called_once_with(self.stage, self.profile, BOOT, self.unit_paths)
            with patch.object(sys, 'argv', ['ec2_boot.py', 'boot-rollback']):
                self.assertEqual(boot.main(), 0)
            self.assertFalse(enabled.is_symlink())
            self.assertFalse(trigger.exists())
            self.assertFalse(staged_profile.exists())

    def test_activation_and_deactivation_require_exact_new_boot_and_no_existing_cohort(self):
        directory = boot.runtime_units()
        boot.publish(self.stage, boot.render(self.profile, directory))
        with patch.object(boot, 'ctl', return_value='') as ctl, patch.object(boot, 'boot_id', return_value=OLD_BOOT):
            with self.assertRaisesRegex(boot.BootError, 'boot that staged'):
                boot.activate(self.stage, self.profile, OLD_BOOT, self.unit_paths)
            ctl.assert_not_called()
            self.assertFalse(directory.exists())
        with patch.object(boot, 'ctl', return_value='live.service') as ctl, \
                patch.object(boot, 'boot_id', return_value=BOOT):
            with self.assertRaisesRegex(boot.BootError, 'does not name the current kernel boot'):
                boot.activate(self.stage, self.profile, OLD_BOOT, self.unit_paths)
            with self.assertRaisesRegex(boot.BootError, 'already loaded'):
                boot.activate(self.stage, self.profile, BOOT, self.unit_paths)
            self.assertFalse(directory.exists())
            ctl.return_value = ''
            boot.activate(self.stage, self.profile, BOOT, self.unit_paths)
            self.assertIn(('daemon-reload',), [call.args for call in ctl.call_args_list])
            self.assertEqual(ctl.call_args.args, ('start', '--no-block', '--', boot.TARGET))
            self.assertFalse((directory / 'default.target.wants').exists())
            active = boot.load_profile(directory / boot.PROFILE)
            self.assertEqual(active['activated_boot_id'], BOOT)
            ctl.return_value = 'cohort still active'
            with self.assertRaisesRegex(boot.BootError, 'still active'):
                boot.deactivate(active, BOOT)
            self.assertTrue((directory / boot.PROFILE).exists())
            ctl.return_value = ''
            boot.deactivate(active, BOOT)
            self.assertEqual(ctl.call_args.args, ('daemon-reload',))
            self.assertTrue((self.stage / boot.PROFILE).is_file())
            self.assertFalse((directory / boot.PROFILE).exists())

    def test_old_matching_name_dropin_is_detected_not_replaced(self):
        old = self.directory / (boot.LIFECYCLE + '.d/99-pnp-boot.conf')
        old.parent.mkdir(parents=True)
        old.write_text('[Service]\nExecStart=/previous/command\n')
        files = boot.render(self.profile, boot.runtime_units())
        with self.assertRaisesRegex(boot.BootError, 'conflicting override'):
            boot.verify_manager(self.unit_paths, files, self.profile)
        self.assertEqual(old.read_text(), '[Service]\nExecStart=/previous/command\n')

    def test_checker_qualification_uses_private_full_policy_and_real_boot_check(self):
        path = self.state / 'checker-resources.json'
        with self.assertRaisesRegex(boot.BootError, 'checker qualification failed'):
            boot.qualify_checkers(self.profile)
        gib = 1 << 30
        data = {'slots': 8, 'check_memory_bytes': 12 * gib, 'check_swap_bytes': gib,
                'aggregate_memory_bytes': 100 * gib, 'aggregate_swap_bytes': 9 * gib,
                'host_reserve_bytes': 16 * gib, 'diagnostic_memory_bytes': 4 * gib,
                'diagnostic_swap_bytes': gib, 'diagnostics_qualified_boot_id': BOOT}
        self.private(path, data)
        proc = self.root / 'proc-fixture'
        boot_id = proc / 'sys/kernel/random/boot_id'
        boot_id.parent.mkdir(parents=True)
        boot_id.write_text('00000000-0000-0000-0000-000000000000\n')
        cgroup = self.root / 'cgroup-fixture'
        qualify = boot.checker_admission.qualify
        with patch.object(boot.checker_admission, 'qualify',
                          side_effect=lambda policy: qualify(policy, proc=proc, cgroup=cgroup)):
            with patch.object(boot.subprocess, 'run') as runtime:
                with self.assertRaisesRegex(boot.BootError, 'diagnostic coverage not attested for this boot'):
                    boot.verify_checker_runtime(self.profile)
                runtime.assert_not_called()
            self.assertEqual(json.loads(path.read_bytes()), data)
            boot_id.write_text(BOOT + '\n')
            uid = boot.UID
            groups = cgroup / f'user.slice/user-{uid}.slice/user@{uid}.service/pnp.slice/pnp-heavy.slice'
            for directory, memory, swap in ((groups, 100, 9), (groups / boot.SLICES[1], 96, 8),
                                             (groups / boot.SLICES[2], 4, 1)):
                directory.mkdir(parents=True, exist_ok=True)
                (directory / 'memory.max').write_text(str(memory * gib))
                (directory / 'memory.swap.max').write_text(str(swap * gib))
            (proc / 'meminfo').write_text(f'MemTotal: {128 * gib // 1024} kB\nMemAvailable: {120 * gib // 1024} kB\n')
            boot.qualify_checkers(self.profile)
            self.assertEqual(json.loads(path.read_bytes()), data)
